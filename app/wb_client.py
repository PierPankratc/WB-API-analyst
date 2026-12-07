"""HTTP-клиент официального API продавца Wildberries (учебный стенд *.essentq.ru).

Контракт проверен на живом стенде (только чтения, без изменения данных):
  GET  /api/v3/warehouses                                        -> список складов
  POST /api/v3/stocks/{warehouseId}   {"chrtIds": [...]}          -> текущие остатки
  PUT  /api/v3/stocks/{warehouseId}   {"stocks": [{"chrtId","amount"}]} -> обновление
  POST /content/v2/get/cards/list                                 -> карточки (курсорная пагинация)
Старое поле "skus" стенд отвергает (400 IncorrectRequestBody), поэтому везде используется chrtId.

Политика повторов: первая попытка + WB_MAX_RETRIES ретраев (по умолчанию 3) — только на
временные сбои (429, 5xx, сеть), с экспоненциальной задержкой и учётом Retry-After.
После исчерпания ретраев ошибка бросается наружу и фиксируется в отчёте и в полном логе.
"""
from __future__ import annotations

import asyncio
import json
import random
import time
from typing import Any, AsyncIterator

import httpx

from .audit import HttpAudit, scrub_headers
from .config import Settings

RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504, 507, 509}
OK_STATUS = {200, 201, 202, 204}


class WBError(Exception):
    """Ошибка обращения к WB API (или сетевая ошибка), готовая для отчёта и лога."""

    def __init__(
        self,
        message: str,
        *,
        url: str = "",
        method: str = "",
        status: int | None = None,
        code: str = "",
        body: str = "",
        request_id: str = "",
        retryable: bool = False,
        attempts: int = 1,
        cause: Any = None,
    ):
        super().__init__(message)
        self.message = message
        self.url = url
        self.method = method
        self.status = status
        self.code = code
        self.body = body
        self.request_id = request_id
        self.retryable = retryable
        self.attempts = attempts
        self.cause = cause

    def short(self) -> str:
        parts = [self.message]
        if self.code:
            parts.append(f"код={self.code}")
        if self.status:
            parts.append(f"HTTP {self.status}")
        if self.request_id:
            parts.append(f"requestId={self.request_id}")
        parts.append(f"попыток={self.attempts}")
        return " | ".join(parts)

    def as_dict(self) -> dict:
        return {
            "message": self.message,
            "code": self.code,
            "status": self.status,
            "request_id": self.request_id,
            "attempts": self.attempts,
            "retryable": self.retryable,
            "url": self.url,
            "method": self.method,
            "body": self.body[:1500],
        }


class RateLimiter:
    """Token bucket + внешний «стоп-кран» по заголовкам лимитов WB.

    Стенд отвечает 429 очень охотно (X-Ratelimit-Remaining падает до 0 уже после первых
    запросов), поэтому кроме собственной частоты лимитер умеет принудительно паузировать
    хост по сигналу 429/Retry-After и при X-Ratelimit-Remaining: 0.
    """

    def __init__(self, rps: float, burst: float | None = None):
        self.rps = max(float(rps or 0), 0.05)
        self.capacity = max(1.0, float(burst) if burst is not None else self.rps)
        self.tokens = self.capacity
        self.updated = time.monotonic()
        self.pause_until = 0.0
        self._lock = asyncio.Lock()
        self.waits = 0

    async def acquire(self, tokens: float = 1.0) -> float:
        """Ждёт разрешения. Возвращает суммарно подождённое время, мс."""
        waited = 0.0
        while True:
            async with self._lock:
                now = time.monotonic()
                self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rps)
                self.updated = now
                wait = max(self.pause_until - now, 0.0)
                if wait <= 0 and self.tokens >= tokens:
                    self.tokens -= tokens
                    return waited * 1000
                if wait <= 0:
                    wait = (tokens - self.tokens) / self.rps
                self.waits += 1
            await asyncio.sleep(min(wait, 0.5))
            waited += min(wait, 0.5) * 1000

    async def cooldown(self, seconds: float) -> None:
        """Останавливает хост на seconds (используется после 429 и Remaining: 0)."""
        if seconds <= 0:
            return
        async with self._lock:
            self.pause_until = max(self.pause_until, time.monotonic() + seconds)


class WBClient:
    """Асинхронный клиент WB API с логированием обмена, лимитами и ретраями."""

    def __init__(self, settings: Settings, audit: HttpAudit | None = None, transport=None):
        self.s = settings
        self.audit = audit
        self.http = httpx.AsyncClient(
            headers={
                "Authorization": settings.token,
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            timeout=httpx.Timeout(settings.http_timeout, connect=settings.connect_timeout),
            transport=transport,
            follow_redirects=True,
        )
        self.limits: dict[str, RateLimiter] = {
            "marketplace": RateLimiter(settings.marketplace_rps),
            "content": RateLimiter(settings.content_rps),
            "common": RateLimiter(settings.content_rps),
        }
        self.stats = {"requests": 0, "retries": 0, "rate_limited": 0, "errors": 0, "wait_ms": 0.0}

    async def aclose(self) -> None:
        await self.http.aclose()

    def _limiter(self, kind: str) -> RateLimiter:
        return self.limits.get(kind) or self.limits["marketplace"]

    def _backoff(self, attempt: int, headers: dict | None = None) -> float:
        """Задержка перед следующей попыткой: Retry-After / X-Ratelimit-Retry, иначе экспонента с джиттером."""
        delay: float | None = None
        if headers:
            low = {str(k).lower(): v for k, v in dict(headers).items()}
            for key in ("retry-after", "x-ratelimit-retry"):
                raw = low.get(key)
                if raw:
                    try:
                        delay = float(raw)
                    except (TypeError, ValueError):
                        delay = None
                    break
        if delay is None:
            delay = min(self.s.backoff_cap, self.s.backoff_base * (2 ** (attempt - 1)))
            delay += random.uniform(0, min(1.0, delay * 0.25))
        return max(0.2, min(delay, self.s.backoff_cap * 3))

    @staticmethod
    def _pick_code(body: str, headers: dict | None = None) -> str:
        try:
            data = json.loads(body)
        except Exception:
            return ""
        if isinstance(data, dict):
            for key in ("code", "title"):
                val = data.get(key)
                if isinstance(val, str) and val:
                    return val
            val = data.get("errors")
            if isinstance(val, dict) and val:
                return f"errors:{','.join(list(val)[:3])}"
        return ""


    async def request_json(
        self,
        method: str,
        url: str,
        *,
        payload=None,
        kind: str = "marketplace",
        op: str = "",
    ) -> tuple[int, Any, dict]:
        """Выполняет запрос с ретраями.

        Возвращает (status, data, headers) при успехе. Бросает WBError, когда попытки
        исчерпаны (первая попытка + WB_MAX_RETRIES ретраев) или когда ошибка постоянная
        (4xx, кроме 429) — такие повторять бессмысленно, их видно на странице мониторинга.
        """
        limiter = self._limiter(kind)
        total = self.s.attempts_per_request
        last_error: WBError | None = None

        for attempt in range(1, total + 1):
            self.stats["wait_ms"] += await limiter.acquire()
            self.stats["requests"] += 1
            started = time.monotonic()
            if self.audit:
                self.audit.request(
                    op=op,
                    method=method,
                    url=url,
                    headers=dict(self.http.headers),
                    payload=payload,
                    attempt=attempt,
                    attempts_total=total,
                )
            try:
                resp = await self.http.request(method, url, json=payload)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                elapsed = round((time.monotonic() - started) * 1000, 1)
                last_error = WBError(
                    f"Сетевая ошибка {type(exc).__name__}: {exc}",
                    url=url,
                    method=method,
                    retryable=True,
                    attempts=attempt,
                    cause=exc,
                )
                if self.audit:
                    self.audit.response(
                        op=op, method=method, url=url, status=0, headers={}, body="",
                        elapsed_ms=elapsed, attempt=attempt, attempts_total=total, error=exc,
                    )
                self.stats["errors"] += 1
                if attempt < total:
                    self.stats["retries"] += 1
                    await asyncio.sleep(self._backoff(attempt))
                    continue
                raise last_error from exc

            elapsed = round((time.monotonic() - started) * 1000, 1)
            body_text = resp.text or ""
            hdrs = dict(resp.headers)
            if self.audit:
                self.audit.response(
                    op=op, method=method, url=url, status=resp.status_code, headers=hdrs,
                    body=body_text, elapsed_ms=elapsed, attempt=attempt, attempts_total=total,
                )

            if resp.status_code in OK_STATUS:
                if hdrs.get("x-ratelimit-remaining") == "0":
                    await limiter.cooldown(self.s.rate_cooldown)
                if resp.content:
                    try:
                        data = resp.json()
                    except ValueError:
                        data = body_text
                else:
                    data = {}
                return resp.status_code, data, hdrs

            retryable = resp.status_code == 429 or resp.status_code >= 500
            last_error = WBError(
                f"WB ответил HTTP {resp.status_code}",
                url=url,
                method=method,
                status=resp.status_code,
                code=self._pick_code(body_text),
                body=body_text,
                request_id=hdrs.get("x-request-id", ""),
                retryable=retryable,
                attempts=attempt,
            )
            self.stats["errors"] += 1
            if resp.status_code == 429:
                self.stats["rate_limited"] += 1
            if not retryable:
                raise last_error
            if attempt < total:
                self.stats["retries"] += 1
                delay = self._backoff(attempt, hdrs)
                await limiter.cooldown(delay)
                await asyncio.sleep(delay)

        assert last_error is not None
        raise last_error


    # ---------------- высокоуровневые методы ----------------
    @staticmethod
    def chunk(items: list, size: int):
        for i in range(0, len(items), size):
            yield items[i : i + size]

    async def get_warehouses(self) -> list[dict]:
        """GET /api/v3/warehouses — список складов продавца."""
        _, data, _ = await self.request_json(
            "GET", self.s.marketplace_url("/api/v3/warehouses"), kind="marketplace", op="warehouses.list"
        )
        if isinstance(data, dict):
            return data.get("warehouses") or data.get("result") or data.get("data") or []
        return data or []

    async def get_stocks(self, warehouse_id: int, chrt_ids: list[int]) -> dict[int, int]:
        """POST /api/v3/stocks/{warehouseId} — текущие остатки (чтение), батчами по WB_BATCH_SIZE."""
        out: dict[int, int] = {}
        ids = [int(c) for c in chrt_ids]
        url = self.s.marketplace_url(f"/api/v3/stocks/{warehouse_id}")
        for part in self.chunk(ids, self.s.batch_size):
            _, data, _ = await self.request_json(
                "POST", url, payload={"chrtIds": part}, kind="marketplace", op="stocks.read"
            )
            rows = data.get("stocks") if isinstance(data, dict) else data
            for row in rows or []:
                if not isinstance(row, dict):
                    continue
                cid = row.get("chrtId") or row.get("chrtID") or row.get("id")
                if cid is None:
                    continue
                amount = row.get("amount", row.get("qty", row.get("stock", 0)))
                try:
                    out[int(cid)] = int(amount or 0)
                except (TypeError, ValueError):
                    out[int(cid)] = 0
        return out

    async def put_stocks(self, warehouse_id: int, stocks: list[dict]) -> tuple[int, Any, dict]:
        """PUT /api/v3/stocks/{warehouseId} — обновление остатков одним батчем (<=1000 позиций)."""
        url = self.s.marketplace_url(f"/api/v3/stocks/{warehouse_id}")
        return await self.request_json("PUT", url, payload={"stocks": stocks}, kind="marketplace", op="stocks.update")

    async def iter_cards(self, page_size: int = 100, card_filter: dict | None = None) -> AsyncIterator[dict]:
        """POST /content/v2/get/cards/list — курсорная пагинация всех карточек (размеры и баркоды)."""
        cursor: dict = {"limit": page_size}
        url = self.s.content_url("/content/v2/get/cards/list")
        pages = 0
        while pages < 2000:
            _, data, _ = await self.request_json(
                "POST",
                url,
                payload={"settings": {"cursor": cursor, "filter": card_filter or {"withPhoto": -1}}},
                kind="content",
                op="cards.list",
            )
            if not isinstance(data, dict):
                return
            cards = data.get("cards") or []
            pages += 1
            for card in cards:
                yield card
            nxt = data.get("cursor") or {}
            nm_id = nxt.get("nmID") or nxt.get("nmId")
            total = nxt.get("total", len(cards))
            if not cards or total < page_size or not nm_id:
                return
            cursor = {"limit": page_size, "updatedAt": nxt.get("updatedAt"), "nmID": nm_id}

    # ---------------- поставки (ВРК) и коды маркировки ----------------
    async def probe(self, method: str, url: str, payload=None, op: str = "supply.probe") -> dict:
        """Один запрос БЕЗ ретраев и БЕЗ исключений: для проверки доступности маршрутов.

        Возвращает {status, allow, detail}. Сетевой сбой превращается в {"status": None}:
        зонд не должен уронить проход и не должен ничего изменить в WB.
        """
        limiter = self._limiter("marketplace")
        self.stats["wait_ms"] += await limiter.acquire()
        self.stats["requests"] += 1
        started = time.monotonic()
        if self.audit:
            self.audit.request(op=op, method=method, url=url, headers=dict(self.http.headers),
                               payload=payload, attempt=1, attempts_total=1)
        try:
            resp = await self.http.request(method, url, json=payload)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            if self.audit:
                self.audit.response(op=op, method=method, url=url, status=0, headers={}, body="",
                                    elapsed_ms=round((time.monotonic() - started) * 1000, 1),
                                    attempt=1, attempts_total=1, error=exc)
            self.stats["errors"] += 1
            return {"status": None, "allow": "", "detail": f"{type(exc).__name__}: {exc}"}
        body = resp.text or ""
        detail = ""
        try:
            parsed = json.loads(body)
            if isinstance(parsed, dict):
                detail = str(parsed.get("detail") or parsed.get("message") or "")
        except ValueError:
            pass
        if self.audit:
            self.audit.response(op=op, method=method, url=url, status=resp.status_code,
                                headers=dict(resp.headers), body=body,
                                elapsed_ms=round((time.monotonic() - started) * 1000, 1),
                                attempt=1, attempts_total=1)
        return {"status": resp.status_code, "allow": resp.headers.get("allow", ""), "detail": detail}

    @staticmethod
    def _route_exists(res: dict) -> bool:
        """Маршрут существует, если WB ответил не «path not found».

        404 с detail="path not found" — маршрута у шлюза нет вовсе; 404 с любым другим текстом
        («поставка не найдена») — маршрут рабочий, ему не хватает данных.
        """
        status = res.get("status")
        if status is None:
            return False
        if status == 404:
            return "path not found" not in str(res.get("detail") or "").lower()
        return True

    async def probe_supply_routes(self) -> dict:
        """Read-only зонд: умеет ли этот контур поставки и передачу кодов маркировки.

        Проверено вручную на учебном стенде *.essentq.ru: `/api/v3/supplies` отвечает 405 с
        `Allow: POST` (только создание), а `/api/v3/supplies/{id}`, `.../assignements`,
        `.../wares`, `.../exemplars` — 404 «path not found». Зонд использует только GET и
        OPTIONS, поэтому ничего не создаёт и не меняет.
        """
        base = self.s.marketplace_url("/api/v3/supplies")
        probes = {
            "supplies_root": await self.probe("GET", base),
            "supply_get": await self.probe("GET", base + "/0"),
            "assignements_get": await self.probe("GET", base + "/0/assignements?page=0&limit=1"),
            "wares_get": await self.probe("GET", base + "/0/wares?page=0&limit=1"),
            "exemplars_options": await self.probe("OPTIONS", base + "/0/exemplars"),
        }
        allow = str(probes["supplies_root"].get("allow") or "").upper()
        return {
            "can_create": "POST" in allow,
            "can_read_supply": self._route_exists(probes["supply_get"]),
            "can_read_assignements": self._route_exists(probes["assignements_get"]),
            "can_add_wares": self._route_exists(probes["wares_get"]),
            "can_set_codes": self._route_exists(probes["exemplars_options"]),
            "probes": probes,
        }

    async def create_supply(self, warehouse_id: int, codes: list[str] | None = None, complete: bool = True) -> str:
        """POST /api/v3/supplies — создать поставку (ВРК) со склада FBS.

        Тело по контракту WB: {"targets": [{"warehouseId": N, "codes": [...]}], "isComplete": bool},
        где codes — коды маркировки единиц товара. Возвращает id поставки.
        """
        _, data, _ = await self.request_json(
            "POST",
            self.s.marketplace_url("/api/v3/supplies"),
            payload={
                "targets": [{"warehouseId": int(warehouse_id), "codes": list(codes or [])}],
                "isComplete": bool(complete),
            },
            kind="marketplace",
            op="supply.create",
        )
        return str((data or {}).get("id") or "")

    async def get_supply(self, supply_id: str) -> dict:
        """GET /api/v3/supplies/{supplyId} — сведения о поставке (состав, статус, задания)."""
        _, data, _ = await self.request_json(
            "GET", self.s.marketplace_url(f"/api/v3/supplies/{supply_id}"),
            kind="marketplace", op="supply.read",
        )
        return data if isinstance(data, dict) else {"raw": data}

    async def list_assignements(self, supply_id: str, page: int = 0, limit: int = 100) -> list[dict]:
        """GET /api/v3/supplies/{supplyId}/assignements — задания поставки.

        Именно в задании живут qty (сколько единиц), kinmuQty (сколько нужно кодов маркировки)
        и kinmuBar (уже закреплённые коды) — по ним сверяется наш план с тем, что принял WB.
        """
        _, data, _ = await self.request_json(
            "GET",
            self.s.marketplace_url(f"/api/v3/supplies/{supply_id}/assignements?page={page}&limit={limit}"),
            kind="marketplace", op="supply.assignements",
        )
        if isinstance(data, dict):
            return data.get("assignements") or data.get("result") or []
        return data or []

    async def add_supply_wares(self, supply_id: str, wares: list[dict]) -> None:
        """POST /api/v3/supplies/{supplyId}/wares — заложить товары в поставку.

        wares: [{"scId": <chrtId размера>, "assignId": <id задания>}].
        """
        await self.request_json(
            "POST", self.s.marketplace_url(f"/api/v3/supplies/{supply_id}/wares"),
            payload={"wares": list(wares)}, kind="marketplace", op="supply.wares",
        )

    async def set_supply_codes(self, supply_id: str, assignments: list) -> None:
        """POST /api/v3/supplies/{supplyId}/exemplars — передать коды маркировки по единицам.

        assignments — список app.marking.SupplyAssignment. Тело:
        {"exemplars": [{"scId": <chrtId>, "bars": [{"codeId": "<код GS1>", "barcode": "<баркод>"}]}]}.
        Все имена полей собраны в одном месте: если боевой контур потребует другого, правка здесь.
        """
        exemplars = [
            {
                "scId": int(a.chrt_id),
                "bars": [{"codeId": code, "barcode": a.barcode} for code in a.codes],
            }
            for a in assignments
        ]
        await self.request_json(
            "POST", self.s.marketplace_url(f"/api/v3/supplies/{supply_id}/exemplars"),
            payload={"exemplars": exemplars}, kind="marketplace", op="supply.codes",
        )

    async def cancel_supply(self, supply_id: str) -> dict:
        """DELETE /api/v3/supplies/{supplyId} — отменить поставку (откат частично сделанного)."""
        _, data, _ = await self.request_json(
            "DELETE", self.s.marketplace_url(f"/api/v3/supplies/{supply_id}"),
            kind="marketplace", op="supply.cancel",
        )
        return data if isinstance(data, dict) else {"raw": data}

    def rate_snapshot(self) -> dict:
        """Состояние лимитеров и счётчиков — для страницы мониторинга."""
        return {
            **self.stats,
            "limits": {
                kind: {"rps": lim.rps, "tokens": round(lim.tokens, 2), "paused": lim.pause_until > time.monotonic()}
                for kind, lim in self.limits.items()
            },
        }




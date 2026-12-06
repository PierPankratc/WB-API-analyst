"""Оркестратор синхронизации остатков: один проход = файл -> план -> батчи в WB -> отчёт.

Как выполняются требования ТЗ:
  1. раз в минуту читать stocks.csv            -> Scheduler (ниже), интервал из настройки;
  2. передавать остатки через официальный API  -> WBClient (chrtId, PUT /api/v3/stocks/{id});
  3. каждый товар видно отдельно               -> батчи + изоляция ошибок дроблением до 1 позиции,
                                                 у каждого сбоя есть barcod/chrtId/ответ WB;
  4. остатки всегда актуальны, задержка недопустима -> перед записью читаем текущие остатки WB
                                                 и шлём только дельту, поэтому полный ассортимент
                                                 (≈3000) обновляется за секунды, а не за 10 минут;
  5. нет файла / пустой файл -> обнулить всё   -> режим reset_all (плюс защита от ложной перезаписи
                                                 и подтверждение оператора при опасном сценарии);
  6. ошибка WB -> повторять                    -> ретраи внутри прохода + перенос в pending и
                                                 повтор на следующих проходах, пока не пройдёт;
  7. подробный лог                             -> HttpAudit пишет запросы/ответы целиком;
  8. страница мониторинга                      -> app/web.py читает состояние из Store.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .audit import HttpAudit, now_iso
from .config import Settings
from .csv_parser import Issue, Snapshot, read_csv_file
from .storage import Store, trim_issues
from .wb_client import WBClient, WBError

MODE_DELTA = "delta"
MODE_FULL = "full"
MODE_RESET = "reset_all"
MODE_SHRINK = "shrink_guard"
MODE_SKIP = "skipped"

STATUS_OK = "ok"
STATUS_PARTIAL = "ok_with_errors"
STATUS_ERROR = "error"
STATUS_WAIT_WAREHOUSE = "awaiting_warehouse_confirmation"
STATUS_WAIT_RESET = "awaiting_reset_confirmation"


@dataclass
class Catalog:
    """Связка баркод <-> chrtId, собранная из карточек WB."""

    chrt_to_skus: dict[int, list[str]] = field(default_factory=dict)
    sku_to_chrts: dict[str, list[int]] = field(default_factory=dict)
    chrt_to_nm: dict[int, int | None] = field(default_factory=dict)
    chrt_to_vendor: dict[int, str] = field(default_factory=dict)
    cards: int = 0
    source: str = "api"
    fetched_at: str = ""
    stale: bool = False

    @property
    def chrt_ids(self) -> list[int]:
        return list(self.chrt_to_skus)

    @classmethod
    def from_rows(cls, rows: list[dict], source: str = "cache", cards: int = 0) -> "Catalog":
        cat = cls(source=source, cards=cards or len({r.get("nm_id") for r in rows}))
        if rows:
            cat.fetched_at = rows[0].get("updated_at", "")
        for row in rows:
            cid = int(row["chrt_id"])
            skus = [str(s) for s in (row.get("skus") or [])]
            cat.chrt_to_skus[cid] = skus
            cat.chrt_to_nm[cid] = row.get("nm_id")
            cat.chrt_to_vendor[cid] = row.get("vendor_code") or ""
            for sku in skus:
                cat.sku_to_chrts.setdefault(sku, []).append(cid)
        return cat


@dataclass
class Plan:
    """Что именно надо отправить в WB: chrtId -> остаток, плюс всё, что не вошло."""

    desired: dict[int, int] = field(default_factory=dict)
    sku_of: dict[int, str] = field(default_factory=dict)
    issues: list[Issue] = field(default_factory=list)
    unknown_barcodes: list[str] = field(default_factory=list)
    mode: str = MODE_DELTA

    @property
    def error_issues(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == "error"]


@dataclass
class PassReport:
    """Итог одного прохода — именно эти цифры видит страница мониторинга."""

    run_id: int = 0
    trigger: str = "timer"
    mode: str = MODE_DELTA
    status: str = STATUS_OK
    message: str = ""
    started_at: str = ""
    finished_at: str = ""
    duration_ms: int = 0
    counters: dict = field(default_factory=dict)
    issues: list[dict] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)
    gate: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status in (STATUS_OK, STATUS_PARTIAL)

    def as_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "trigger": self.trigger,
            "mode": self.mode,
            "status": self.status,
            "message": self.message,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_ms": self.duration_ms,
            "counters": self.counters,
            "issues": self.issues,
            "errors": self.errors,
            "gate": self.gate,
        }


class SyncService:
    """Главный сервис: склад, каталог, план обновления, батчи, ретраи, отчёт."""

    def __init__(self, settings: Settings, store: Store, client: WBClient, audit: HttpAudit, logger):
        self.s = settings
        self.store = store
        self.client = client
        self.audit = audit
        self.log = logger
        self.lock = asyncio.Lock()
        self.catalog: Catalog | None = None
        self.state = {
            "running": False,
            "last_report": None,
            "gate": None,
            "pass_started_at": "",
            "next_run_at": "",
            "passes": 0,
        }
        # Бюджет HTTP-запросов текущего прохода (пересобирается в apply_changes)
        self._requests_left = 0
        self._budget_logged = False

    # ---------------- склад ----------------
    async def resolve_warehouse(self) -> tuple[int | None, list[dict], str]:
        """Выбирает склад FBS. Возвращает (warehouse_id, активные склады, сообщение).

        Порядок: явная настройка -> подтверждённый оператором -> единственный склад на
        аккаунте. Если складов несколько и выбор никто не подтвердил, сервис останавливается
        и ждёт подтверждения — это тот самый случай «первый запуск» из ТЗ.
        """
        try:
            warehouses = await self.client.get_warehouses()
        except WBError as exc:
            self.log.error("WAREHOUSES_FAILED %s", exc.short())
            return None, [], f"Не удалось получить список складов: {exc.short()}"

        active = [w for w in warehouses if not w.get("isDeleting")]
        configured = self.s.warehouse_id
        if configured:
            match = next((w for w in active if int(w.get("id", 0)) == int(configured)), None)
            if match is None:
                return None, active, (
                    f"Склад id={configured} из настройки не найден среди активных: "
                    f"{[(w.get('id'), w.get('name')) for w in active]}"
                )
            self.store.kv_set(
                "warehouse_confirmed", {"id": match["id"], "name": match.get("name", ""), "by": "config"}
            )
            return int(match["id"]), active, f"Склад задан настройкой: {match.get('name')} (id={match['id']})"

        confirmed = self.store.kv_get("warehouse_confirmed") or {}
        cid = confirmed.get("id")
        if cid and any(int(w.get("id", 0)) == int(cid) for w in active):
            return int(cid), active, f"Склад подтверждён оператором: {confirmed.get('name')} (id={cid})"

        if len(active) == 1:
            w = active[0]
            self.store.kv_set("warehouse_confirmed", {"id": w["id"], "name": w.get("name", ""), "by": "auto"})
            return int(w["id"]), active, f"Один активный склад, выбран автоматически: {w.get('name')}"

        return None, active, (
            f"На аккаунте {len(active)} складов — автоматический выбор невозможен, нужно подтверждение оператора"
        )

    # ---------------- каталог ----------------
    async def ensure_catalog(self, force: bool = False) -> Catalog:
        """Возвращает связку баркод <-> chrtId. По возможности из кэша SQLite, иначе из Content API."""
        info = self.store.catalog_info()
        fresh = False
        if info.get("fetched_at") and info.get("count"):
            try:
                age = (datetime.now(timezone.utc) - datetime.fromisoformat(str(info["fetched_at"]))).total_seconds()
                fresh = age < self.s.catalog_ttl
            except ValueError:
                fresh = False
        if fresh and not force:
            cat = Catalog.from_rows(self.store.load_catalog(), source="cache")
            self.catalog = cat
            return cat

        self.log.info("CATALOG_REFRESH force=%s", force)
        rows: list[dict] = []
        cards = 0
        async for card in self.client.iter_cards():
            cards += 1
            for size in card.get("sizes") or []:
                cid = size.get("chrtID") or size.get("chrtId")
                if cid is None:
                    continue
                rows.append(
                    {
                        "chrt_id": int(cid),
                        "nm_id": card.get("nmID") or card.get("nmId"),
                        "skus": [str(s) for s in (size.get("skus") or [])],
                        "vendor_code": card.get("vendorCode") or "",
                    }
                )
        if not rows:
            cached = self.store.load_catalog()
            if cached:
                self.log.warning("CATALOG_EMPTY использую кэш (%d записей)", len(cached))
                cat = Catalog.from_rows(cached, source="cache-stale", cards=cards)
                cat.stale = True
                self.catalog = cat
                return cat
            raise RuntimeError("Content API вернул ноль карточек, и кэш пуст")

        self.store.replace_catalog(rows)
        cat = Catalog.from_rows(rows, source="api", cards=cards)
        self.catalog = cat
        self.log.info(
            "CATALOG_LOADED карточек=%d размеров=%d баркодов=%d", cards, len(rows), len(cat.sku_to_chrts)
        )
        return cat


    # ---------------- план обновления ----------------
    def build_plan(self, snap: Snapshot, catalog: Catalog, mode: str) -> Plan:
        """Превращает выгрузку в план «chrtId -> остаток» для конкретного склада.

        Правила:
          * баркоды, которых нет в карточках WB, в план не попадают (их некуда отправлять) —
            они идут в отчёт как SKU_NOT_IN_CATALOG;
          * размеры WB, чьи баркоды не попали в выгрузку, получают 0 (не продать лишнего);
          * если у одного размера несколько баркодов с разными остатками — 0 + ошибка в отчёт;
          * при недоступной выгрузке (mode=reset_all) обнуляются все размеры.
        """
        plan = Plan(mode=mode)
        plan.issues.extend(snap.issues)

        if mode == MODE_RESET:
            for cid, skus in catalog.chrt_to_skus.items():
                plan.desired[cid] = 0
                plan.sku_of[cid] = skus[0] if skus else ""
            reason = snap.error or "файл выгрузки пуст или в нём нет годных строк"
            plan.issues.append(
                Issue(
                    "RESET_ALL",
                    f"Выгрузка недоступна ({reason}) — обнуляем все {len(plan.desired)} размеров склада",
                )
            )
            return plan

        for cid, skus in catalog.chrt_to_skus.items():
            plan.sku_of[cid] = skus[0] if skus else ""
            seen: dict[int, list[str]] = {}
            for sku in skus:
                item = snap.items.get(sku)
                if item is not None:
                    seen.setdefault(item.amount, []).append(sku)
            if not seen:
                plan.desired[cid] = 0
                plan.issues.append(
                    Issue(
                        "NOT_IN_EXPORT",
                        "Ни один баркод размера не попал в выгрузку — отправляем 0, чтобы не продать лишнего",
                        barcode=",".join(skus),
                        applied=0,
                    )
                )
                continue
            if len(seen) > 1:
                amounts = sorted(seen)
                applied = 0
                if self.s.conflict_policy == "min":
                    applied = max(0, amounts[0])
                elif self.s.conflict_policy == "max":
                    applied = min(amounts[-1], self.s.max_amount)
                plan.desired[cid] = applied
                plan.issues.append(
                    Issue(
                        "CHRT_CONFLICT",
                        f"Размер {cid} закрыт несколькими баркодами с разными остатками {amounts} — "
                        f"отправляем {applied} (политика CONFLICT_POLICY={self.s.conflict_policy})",
                        barcode=",".join(skus),
                        applied=applied,
                    )
                )
                continue
            amount = next(iter(seen))
            plan.desired[cid] = amount
            plan.sku_of[cid] = seen[amount][0]

        unknown = [b for b in snap.items if b not in catalog.sku_to_chrts]
        plan.unknown_barcodes = sorted(unknown)
        for barcode in plan.unknown_barcodes:
            item = snap.items[barcode]
            plan.issues.append(
                Issue(
                    "SKU_NOT_IN_CATALOG",
                    f"Баркод нет среди карточек WB — остаток {item.amount} отправить некуда",
                    barcode=barcode,
                    line_no=item.line_no,
                    raw=item.raw,
                )
            )
        return plan

    def reset_signature(self, mode: str, snap: Snapshot, known: int) -> str:
        """Подпись опасного сценария: подтверждение действует только для неё, а не «навсегда»."""
        return f"{mode}:{known}:{snap.signature()}"

    def confirmation_needed(
        self, mode: str, signature: str, covered: int, known: int, prev_covered: int = 0
    ) -> tuple[bool, dict]:
        """Нужно ли остановиться и ждать подтверждения оператора."""
        if not self.s.require_confirmation or self.s.auto_confirm_reset:
            return False, {}
        confirmed = self.store.kv_get("reset_confirmed") or {}
        if confirmed.get("signature") == signature:
            return False, {}
        if mode == MODE_RESET:
            message = (
                "Файл выгрузки отсутствует или пуст. По ТЗ остатки нужно обнулить, но это "
                f"обнулит весь склад ({known} размеров). Подтвердите действие кнопкой на странице "
                "мониторинга, флагом --confirm-reset или настройкой AUTO_CONFIRM_RESET=true."
            )
        else:
            message = (
                f"Выгрузка резко усохла: было покрыто {prev_covered} размеров, стало {covered} "
                f"(порог {int(self.s.reset_guard_ratio * 100)}%). Непокрытые размеры получат 0 — всего "
                f"на складе {known} размеров. Возможно, складская программа выгрузила файл частично: "
                "подтвердите обнуление или разберитесь с выгрузкой."
            )
        return True, {
            "type": STATUS_WAIT_RESET,
            "signature": signature,
            "mode": mode,
            "message": message,
            "covered": covered,
            "prev_covered": prev_covered,
            "known": known,
        }

    # ---------------- чтение текущего состояния WB ----------------
    async def read_current(self, warehouse_id: int, chrt_ids: list[int]) -> tuple[dict[int, int], bool, Issue | None]:
        """Читает остатки WB.

        Возвращает (остатки, удалось_ли_прочитать, предупреждение). Флаг успеха важен: пустой
        ответ («на складе нет ни одной записи») — это НЕ отказ. Если путать их между собой,
        локальный снимок начнёт подменять реальный ноль на складе, и мы перестанем отправлять
        остатки, которые склад уже потерял.
        """
        try:
            return await self.client.get_stocks(warehouse_id, chrt_ids), True, None
        except WBError as exc:
            self.log.error("STOCKS_READ_FAILED %s", exc.short())
            return {}, False, Issue(
                "STOCKS_READ_FAILED",
                f"Текущие остатки WB прочитать не удалось ({exc.short()}) — сверяюсь с локальным снимком",
            )


    # ---------------- отправка батчами ----------------
    def _mark_budget_exceeded(self, failed: list[dict], batch: list[tuple[int, int, str]]) -> None:
        """Позиции, до которых не хватило бюджета запросов: повторятся в следующем проходе."""
        if not self._budget_logged:
            self.log.error("REQUEST_BUDGET_EXCEEDED бюджет=%d — остаток переносится в следующий проход",
                           self.s.max_requests_per_pass)
            self._budget_logged = True
        for cid, amt, sku in batch:
            failed.append(
                {
                    "chrt_id": int(cid),
                    "sku": sku,
                    "amount": int(amt),
                    "status": None,
                    "code": "REQUEST_BUDGET_EXCEEDED",
                    "error": f"Исчерпан бюджет запросов на проход ({self.s.max_requests_per_pass})",
                    "detail": "",
                    "request_id": "",
                    "attempts": 0,
                }
            )

    async def apply_changes(self, warehouse_id: int, changes: list[tuple[int, int, str]]) -> tuple[list[int], list[dict]]:
        """Отправляет изменения батчами по WB_BATCH_SIZE. Возвращает (успешные chrtId, список сбоев)."""
        ok: list[int] = []
        failed: list[dict] = []
        batches = list(WBClient.chunk(changes, self.s.batch_size))
        self._requests_left = self.s.max_requests_per_pass
        self._budget_logged = False
        self.log.info(
            "SEND_START позиций=%d батчей=%d склад=%s бюджет_запросов=%d",
            len(changes), len(batches), warehouse_id, self.s.max_requests_per_pass,
        )
        for batch in batches:
            if self._requests_left <= 0:
                self._mark_budget_exceeded(failed, batch)
                continue
            await self._send_batch(warehouse_id, batch, ok, failed)
        self.log.info("SEND_DONE обновлено=%d сбоев=%d", len(ok), len(failed))
        return ok, failed

    async def _send_batch(
        self,
        warehouse_id: int,
        batch: list[tuple[int, int, str]],
        ok: list[int],
        failed: list[dict],
        depth: int = 0,
    ) -> None:
        """Один батч: попытка -> при ПОСТОЯННОЙ отказе дробление до конкретной позиции.

        Дробим только когда ошибка постоянная (400/409/422 — WB отверг содержимое): так мы
        находим виновника и отправляем здоровые позиции. При временном отказе (429, 5xx, сеть)
        дробление бессмысленно и вредно: лимиты не пройдут ни с какой позиции, а батч из 1000
        превратится в тысячи запросов. Такой батч целиком уходит в очередь повторов и
        повторяется в следующем проходе.
        """
        if self._requests_left <= 0:
            self._mark_budget_exceeded(failed, batch)
            return
        self._requests_left -= 1
        payload = [{"chrtId": int(cid), "amount": int(amt)} for cid, amt, _ in batch]
        try:
            status, data, headers = await self.client.put_stocks(warehouse_id, payload)
        except WBError as exc:
            splittable = (
                len(batch) > 1
                and self.s.isolate_errors
                and not exc.retryable
                and depth < 12
                and self._requests_left > 0
            )
            if splittable:
                mid = len(batch) // 2
                self.log.warning(
                    "BATCH_SPLIT позиций=%d глубина=%d причина=%s", len(batch), depth, exc.short()
                )
                await self._send_batch(warehouse_id, batch[:mid], ok, failed, depth + 1)
                await self._send_batch(warehouse_id, batch[mid:], ok, failed, depth + 1)
                return
            self.log.error(
                "%s попытки=%d HTTP=%s код=%s requestId=%s позиции=%d временная=%s",
                "BATCH_REJECTED" if exc.retryable else "STOCK_UPDATE_FAILED",
                exc.attempts, exc.status, exc.code, exc.request_id, len(batch), exc.retryable,
            )
            for cid, amt, sku in batch:
                failed.append(
                    {
                        "chrt_id": int(cid),
                        "sku": sku,
                        "amount": int(amt),
                        "status": exc.status,
                        "code": exc.code or ("RATE_LIMITED" if exc.status == 429 else "WB_ERROR"),
                        "error": exc.message,
                        "detail": (exc.body or "")[:800],
                        "request_id": exc.request_id,
                        "attempts": exc.attempts,
                    }
                )
            return

        bad = self._item_errors(data, batch)
        if not bad:
            ok.extend(int(cid) for cid, _, _ in batch)
            return

        good = [row for row in batch if int(row[0]) not in bad]
        subset = [row for row in batch if int(row[0]) in bad]
        ok.extend(int(cid) for cid, _, _ in good)
        if (
            len(subset) < len(batch)
            and len(batch) > 1
            and self.s.isolate_errors
            and depth < 12
            and self._requests_left > 0
        ):
            self.log.warning("PARTIAL_BATCH WB отклонил %d из %d — повторяю только отклонённые", len(subset), len(batch))
            await self._send_batch(warehouse_id, subset, ok, failed, depth + 1)
            return
        for cid, amt, sku in subset:
            failed.append(
                {
                    "chrt_id": int(cid),
                    "sku": sku,
                    "amount": int(amt),
                    "status": status,
                    "code": "WB_ITEM_REJECTED",
                    "error": bad.get(int(cid), "WB отклонил позицию"),
                    "detail": "",
                    "request_id": headers.get("x-request-id", ""),
                    "attempts": 1,
                }
            )
        self.log.error("STOCK_UPDATE_FAILED позиции=%d WB отклонил их в ответе 200: %s", len(subset), list(bad.items())[:5])

    @staticmethod
    def _item_errors(data, batch: list[tuple[int, int, str]]) -> dict[int, str]:
        """Разбирает частичные ошибки в ответе WB (errors.ids / errors.stocks / errors)."""
        out: dict[int, str] = {}
        if not isinstance(data, dict):
            return out
        errs = data.get("errors")
        if not errs:
            return out
        by_sku = {str(sku): int(cid) for cid, _, sku in batch}

        def add(cid, msg):
            if cid is None:
                return
            try:
                out[int(cid)] = str(msg)[:300]
            except (TypeError, ValueError):
                return

        def walk(node):
            if isinstance(node, dict):
                cid = node.get("chrtId") or node.get("chrtID") or node.get("id")
                if cid is None and node.get("sku"):
                    cid = by_sku.get(str(node["sku"]))
                msg = node.get("message") or node.get("error") or node.get("title") or "WB отклонил позицию"
                if cid is not None:
                    add(cid, msg)
                else:
                    for value in node.values():
                        walk(value)
            elif isinstance(node, (list, tuple)):
                for value in node:
                    walk(value)
            elif isinstance(node, (int, str)):
                try:
                    add(int(node), "WB отклонил позицию")
                except (TypeError, ValueError):
                    add(by_sku.get(str(node)), "WB отклонил позицию")

        if isinstance(errs, dict):
            for key in ("ids", "stocks", "other", "sks"):
                if key in errs:
                    walk(errs[key])
        else:
            walk(errs)
        return out


    # ---------------- один проход ----------------
    async def run_pass(self, trigger: str = "timer", force_full: bool = False) -> PassReport:
        """Точка входа: один проход под mutex (ручной запуск не перекрывается с плановым)."""
        async with self.lock:
            self.state["running"] = True
            self.state["gate"] = None
            self.state["pass_started_at"] = now_iso()
            self._stats_start = {
                key: self.client.stats.get(key, 0) for key in ("requests", "retries", "rate_limited", "errors")
            }
            run_id = self.store.start_run(trigger, MODE_DELTA)
            report = PassReport(run_id=run_id, trigger=trigger, started_at=self.state["pass_started_at"])
            t0 = time.monotonic()
            try:
                await self._pass(report, force_full)
            except Exception as exc:  # noqa: BLE001 - один сломанный проход не роняет сервис
                self.log.exception("PASS_CRASH")
                report.status = STATUS_ERROR
                report.message = f"{type(exc).__name__}: {exc}"
            finally:
                report.duration_ms = int((time.monotonic() - t0) * 1000)
                report.finished_at = now_iso()
                self._persist(report)
                self.state["running"] = False
                self.state["last_report"] = report.as_dict()
                self.state["passes"] += 1
            return report

    async def _pass(self, report: PassReport, force_full: bool) -> None:
        self.log.info(
            "PASS_START trigger=%s склад_из_настройки=%s файл=%s",
            report.trigger, self.s.warehouse_id, self.s.stocks_csv_path,
        )

        # 1. Склад
        wh_id, warehouses, message = await self.resolve_warehouse()
        report.message = message
        report.counters["warehouse_id"] = wh_id
        if wh_id is None:
            report.status = STATUS_ERROR if not warehouses else STATUS_WAIT_WAREHOUSE
            report.gate = {
                "type": STATUS_WAIT_WAREHOUSE,
                "message": message,
                "warehouses": [
                    {"id": w.get("id"), "name": w.get("name"), "office_id": w.get("officeId")}
                    for w in warehouses
                ],
            }
            report.issues.append(Issue("WAREHOUSE_GATE", message).as_dict())
            self.state["gate"] = report.gate
            self.log.warning("AWAITING_CONFIRMATION %s", message)
            return

        # 2. Каталог карточек (баркод <-> chrtId)
        catalog = await self.ensure_catalog()
        known = len(catalog.chrt_to_skus)
        report.counters.update(
            {"catalog": known, "catalog_source": catalog.source, "catalog_cards": catalog.cards}
        )
        if catalog.stale:
            report.issues.append(
                Issue("CATALOG_FROM_CACHE", "Карточки взяты из кэша: Content API не ответил").as_dict()
            )
        if known == 0:
            report.status = STATUS_ERROR
            report.message = "В кабинете нет ни одной карточки с размерами — обновлять нечего"
            return

        # 3. Выгрузка. Если файла нет или он пуст/битый — перечитываем: складская программа
        #    может перезаписывать stocks.csv неатомарно.
        snap = read_csv_file(self.s.stocks_csv_path, self.s.max_amount)
        if not snap.usable:
            self.log.warning(
                "CSV_UNUSABLE blocked=%s %s — перечитаю через %.1f с",
                snap.blocked, snap.error or "файл пуст", self.s.file_stability_delay,
            )
            await asyncio.sleep(self.s.file_stability_delay)
            again = read_csv_file(self.s.stocks_csv_path, self.s.max_amount)
            if again.usable and not snap.usable:
                report.issues.append(
                    Issue(
                        "CSV_REREAD_OK",
                        "Первое чтение выгрузки не удалось (файл перезаписывался), второе — нормально",
                    ).as_dict()
                )
            snap = again

        # 3а. Файл существует, но читается плохо (его держит складская программа) — это НЕ случай
        #     «остатков нет». Обнулять склад из-за блокировки нельзя: проход пропускается,
        #     в WB не уходит ни один запрос, остатки остаются как были, ошибка видна на странице.
        if snap.blocked and not snap.usable:
            report.mode = MODE_SKIP
            report.status = STATUS_ERROR
            report.message = (
                f"Файл выгрузки существует, но не читается ({snap.error}). Проход пропущен: "
                "остатки на WB не менялись. Повторю через минуту."
            )
            report.issues.append(
                Issue("CSV_LOCKED", report.message, line_no=None, raw=str(self.s.stocks_csv_path)).as_dict()
            )
            report.counters.update(
                {
                    "file_exists": int(snap.exists),
                    "file_empty": int(snap.empty),
                    "file_blocked": 1,
                    "file_size": snap.size,
                    "csv_rows": 0,
                    "csv_items": 0,
                    "planned": 0,
                    "updated": 0,
                    "failed": 0,
                }
            )
            self.log.error("PASS_SKIPPED %s", report.message)
            return

        # 4. Режим прохода. «Усыхание» сравниваем с предыдущим проходом, а не с размером каталога:
        #    выгрузка вправе постоянно покрывать только часть ассортимента, но не должна внезапно терять её.
        prev_covered = int(self.store.kv_get("last_covered") or 0)
        if snap.usable:
            covered = sum(
                1 for cid, skus in catalog.chrt_to_skus.items() if any(s in snap.items for s in skus)
            )
            mode = MODE_SHRINK if prev_covered and covered < prev_covered * self.s.reset_guard_ratio else MODE_DELTA
        else:
            covered = 0
            mode = MODE_RESET
        report.mode = mode
        report.counters.update(
            {
                "csv_rows": snap.rows_data,
                "csv_items": len(snap.items),
                "covered": covered,
                "file_exists": int(snap.exists),
                "file_empty": int(snap.empty),
                "file_blocked": 0,
                "file_size": snap.size,
                "file_sha": snap.sha256[:16],
            }
        )
        plan = self.build_plan(snap, catalog, mode)
        report.issues = [i.as_dict() for i in plan.issues]
        if mode == MODE_SHRINK:
            report.issues.append(
                Issue(
                    "SHRINK_DETECTED",
                    f"Покрытие выгрузки упало с {prev_covered} до {covered} размеров "
                    f"(порог {int(self.s.reset_guard_ratio * 100)}%): непокрытые отправлены в 0. "
                    "Проверьте, не выгрузила ли складская программа частичный файл.",
                ).as_dict()
            )
        await self._finish_pass(report, wh_id, plan, known, covered, prev_covered, mode, snap, force_full)


    async def _finish_pass(
        self,
        report: PassReport,
        wh_id: int,
        plan: Plan,
        known: int,
        covered: int,
        prev_covered: int,
        mode: str,
        snap: Snapshot,
        force_full: bool,
    ) -> None:
        # 5. Опасные режимы (нет файла / выгрузка резко усохла) ждут подтверждения оператора
        if mode in (MODE_RESET, MODE_SHRINK):
            sig = self.reset_signature(mode, snap, known)
            need, gate = self.confirmation_needed(mode, sig, covered, known, prev_covered)
            if need:
                report.status = STATUS_WAIT_RESET
                report.gate = gate
                report.message = gate.get("message", "")
                self.state["gate"] = gate
                self.log.warning("AWAITING_CONFIRMATION %s", report.message)
                return
            self.store.kv_set("reset_confirmed", {"signature": sig, "at": now_iso(), "by": "auto"})

        # 6. Дельта: читаем остатки WB и шлём только расхождения
        current, read_ok, read_issue = await self.read_current(wh_id, list(plan.desired))
        if read_issue:
            report.issues.append(read_issue.as_dict())
            report.counters["stocks_read"] = 0
        else:
            report.counters["stocks_read"] = len(current)
        # Пустой склад — это успешное чтение: сверяемся с пустотой, а не с локальным снимком.
        # Снимок подставляется только когда чтение реально упало.
        if force_full:
            baseline: dict[int, int] = {}
        elif read_ok:
            baseline = current
        else:
            baseline = self.store.load_snapshot()

        changes: list[tuple[int, int, str]] = []
        unchanged = 0
        absent_zero = 0
        for cid, amt in plan.desired.items():
            have = baseline.get(cid)
            if have is None:
                if amt == 0:
                    absent_zero += 1  # записи на складе нет — обнулять нечего
                    continue
                changes.append((cid, amt, plan.sku_of.get(cid, "")))
            elif have == amt:
                unchanged += 1
            else:
                changes.append((cid, amt, plan.sku_of.get(cid, "")))

        # Не прошедшее в прошлых проходах повторяем обязательно (требование «пока не пройдёт»)
        chosen = {cid for cid, _, _ in changes}
        for row in self.store.pending_all():
            cid = int(row["chrt_id"])
            if cid in plan.desired and cid not in chosen:
                changes.append((cid, plan.desired[cid], plan.sku_of.get(cid, "")))
                chosen.add(cid)

        report.counters.update({"planned": len(changes), "unchanged": unchanged, "absent_zero": absent_zero})
        report.counters["unknown_barcodes"] = len(plan.unknown_barcodes)

        # 7. Отправка батчами
        ok_ids, failed = await self.apply_changes(wh_id, changes)
        report.errors = failed
        report.counters.update({"updated": len(ok_ids), "failed": len(failed)})
        self.store.pending_settle(ok_ids, failed)

        # 8. Снимок переданного (пригодится, если чтение остатков WB в следующем проходе упадёт)
        snapshot = self.store.load_snapshot()
        for cid in ok_ids:
            snapshot[int(cid)] = int(plan.desired[int(cid)])
        self.store.save_snapshot(snapshot)

        for f in failed[:200]:
            self.log.error(
                "ОБНОВЛЕНИЕ НЕ ПРОШЛО chrtId=%s баркод=%s остаток=%s попыток=%s HTTP=%s код=%s: %s",
                f["chrt_id"], f["sku"], f["amount"], f["attempts"], f["status"], f["code"], f["error"],
            )

        report.status = STATUS_OK if not failed else STATUS_PARTIAL
        if mode == MODE_DELTA:
            self.store.kv_set("last_covered", covered)
        report.message = (
            f"Склад {wh_id}: обновлено {len(ok_ids)}, без изменений {unchanged + absent_zero}, "
            f"не прошло {len(failed)}; выгрузка {snap.rows_data} строк, размеров в WB {known}"
        )
        self.log.info("PASS_%s %s", report.status.upper(), report.message)

    def _persist(self, report: PassReport) -> None:
        """Сохраняет итог прохода в SQLite (история для страницы мониторинга)."""
        start = getattr(self, "_stats_start", {}) or {}
        for key in ("requests", "retries", "rate_limited", "errors"):
            report.counters[key] = self.client.stats.get(key, 0) - start.get(key, 0)
        issues_json, issues_cut = trim_issues(report.issues)
        errors_json, errors_cut = trim_issues(report.errors)
        if issues_cut or errors_cut:
            report.counters["lists_truncated"] = 1
        c = report.counters
        self.store.finish_run(
            report.run_id,
            status=report.status,
            message=report.message[:1500],
            mode=report.mode,
            trigger=report.trigger,
            file_exists=c.get("file_exists"),
            file_empty=c.get("file_empty"),
            file_size=c.get("file_size"),
            file_sha=c.get("file_sha"),
            rows_total=c.get("csv_rows"),
            rows_data=c.get("csv_rows"),
            csv_items=c.get("csv_items"),
            chrt_known=c.get("catalog"),
            planned=c.get("planned"),
            sent=c.get("planned"),
            updated=c.get("updated"),
            unchanged=(c.get("unchanged", 0) + c.get("absent_zero", 0)),
            failed=c.get("failed"),
            duration_ms=report.duration_ms,
            issues=issues_json,
            errors=errors_json,
        )


    # ---------------- действия оператора и состояние ----------------
    def status_snapshot(self) -> dict:
        """Один снимок всего, что нужно странице мониторинга."""
        state = self.state
        return {
            "running": state["running"],
            "passes": state["passes"],
            "pass_started_at": state["pass_started_at"],
            "next_run_at": state.get("next_run_at", ""),
            "gate": state.get("gate"),
            "last_report": state.get("last_report"),
            "latest_run": self.store.latest_run(),
            "store_stats": self.store.stats(),
            "client": self.client.rate_snapshot(),
            "settings": self.s.public_dict(),
            "warehouse_confirmed": self.store.kv_get("warehouse_confirmed"),
            "reset_confirmed": self.store.kv_get("reset_confirmed"),
            "pending": self.store.pending_all()[:200],
            "runs": self.store.runs(15),
        }

    async def run_now(self, force_full: bool = False):
        """Ручной проход (кнопка «Прогнать сейчас» и режим --once)."""
        return await self.run_pass("manual", force_full=force_full)

    async def confirm_warehouse(self, warehouse_id: int, by: str = "ui") -> dict:
        """Подтверждает выбор склада, когда их несколько, и сразу делает проход."""
        name = ""
        try:
            for w in await self.client.get_warehouses():
                if int(w.get("id", 0)) == int(warehouse_id):
                    name = w.get("name", "")
        except WBError as exc:
            self.log.warning("WAREHOUSE_LOOKUP_FAILED %s", exc.short())
        self.store.kv_set("warehouse_confirmed", {"id": int(warehouse_id), "name": name, "by": by})
        self.log.info("WAREHOUSE_CONFIRMED id=%s (%s) источником %s", warehouse_id, name, by)
        return (await self.run_pass("manual")).as_dict()

    async def confirm_reset(self) -> dict:
        """Подтверждает обнуление склада, если сервис остановился и ждёт разрешения."""
        gate = self.state.get("gate") or {}
        signature = gate.get("signature")
        if not signature:
            return {"error": "Нет сценария, который ждёт подтверждения", "status": self.state.get("gate")}
        self.store.kv_set("reset_confirmed", {"signature": signature, "at": now_iso(), "by": "ui"})
        self.log.warning("RESET_CONFIRMED оператором подпись=%s", signature)
        return (await self.run_pass("manual")).as_dict()


class Scheduler:
    """Планировщик: проход раз в SYNC_INTERVAL_SECONDS, без наложений друг на друга.

    Отсчёт идёт от начала прохода: если проход длиннее интервала, следующий стартует сразу,
    но очереди из прогонов не возникает (run_pass стоит на mutex).
    """

    def __init__(self, service: SyncService, logger):
        self.service = service
        self.log = logger
        self.stop_event = asyncio.Event()
        self.task: asyncio.Task | None = None

    def start(self) -> None:
        if self.task is None or self.task.done():
            self.stop_event.clear()
            self.task = asyncio.create_task(self.loop(), name="wb-stocks-sync-loop")
            self.log.info("SCHEDULER_STARTED интервал=%.0fс", self.service.s.sync_interval)

    async def stop(self) -> None:
        self.stop_event.set()
        if self.task is not None:
            try:
                await asyncio.wait_for(self.task, timeout=30)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self.task.cancel()
            self.task = None

    async def loop(self) -> None:
        interval = self.service.s.sync_interval
        while not self.stop_event.is_set():
            began = time.monotonic()
            try:
                report = await self.service.run_pass("timer")
                if report.status in (STATUS_ERROR, STATUS_WAIT_WAREHOUSE, STATUS_WAIT_RESET):
                    self.log.warning("ПЛАНОВЫЙ_ПРОХОД %s: %s", report.status, report.message)
                else:
                    self.log.info("ПЛАНОВЫЙ_ПРОХОД %s за %d мс", report.status, report.duration_ms)
            except Exception:  # noqa: BLE001 - цикл живёт дальше при любой аварии
                self.log.exception("ПЛАНОВЫЙ_ПРОХОД_УПАЛ")
            self.service.state["next_run_at"] = (
                datetime.fromtimestamp(time.time() + interval, tz=timezone.utc)
                .astimezone()
                .isoformat(timespec="seconds")
            )
            delay = max(0.5, interval - (time.monotonic() - began))
            try:
                await asyncio.wait_for(self.stop_event.wait(), timeout=delay)
                return
            except asyncio.TimeoutError:
                continue







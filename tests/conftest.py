"""Общие фикстуры тестов: настройки во временной папке и WB-клиент с подставным транспортом."""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from app.audit import HttpAudit
from app.config import Settings
from app.storage import Store
from app.sync_service import SyncService
from app.wb_client import WBClient


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    """Настройки в изолированной папке: без сети, с мгновенными ретраями и нулевой паузой файла."""
    return Settings(
        token="TEST-TOKEN-0123456789abcdef",
        warehouse_id=895977,
        stocks_csv_path=tmp_path / "stocks.csv",
        file_stability_delay=0.0,
        sync_interval=60.0,
        batch_size=1000,
        max_retries=3,
        max_amount=100000,
        catalog_ttl=3600.0,
        isolate_errors=True,
        reset_guard_ratio=0.5,
        require_confirmation=True,
        auto_confirm_reset=False,
        http_timeout=5.0,
        connect_timeout=2.0,
        marketplace_rps=1000.0,
        content_rps=1000.0,
        backoff_base=0.001,
        backoff_cap=0.002,
        rate_cooldown=0.001,
        db_path=tmp_path / "state.db",
        log_dir=tmp_path / "logs",
        log_max_bytes=1024 * 1024,
        log_backup_count=1,
        log_bodies=True,
        web_host="127.0.0.1",
        web_port=8000,
    )


@pytest.fixture
def store(settings):
    st = Store(settings.db_path)
    yield st
    st.close()


@pytest.fixture
def audit(settings):
    return HttpAudit(settings.log_dir, settings.log_max_bytes, settings.log_backup_count, True)


def make_service(settings: Settings, handler, store: Store, audit: HttpAudit) -> SyncService:
    """SyncService поверх MockTransport: весь обмен с WB играется локально."""
    client = WBClient(settings, audit, transport=httpx.MockTransport(handler))
    import logging

    logger = logging.getLogger("wbstocks.test")
    logger.addHandler(logging.NullHandler())
    logger.setLevel(logging.CRITICAL)
    return SyncService(settings, store, client, audit, logger)


# ---------- помощники для сборки ответов стенда ----------
WAREHOUSES = [
    {"name": "Склад Люберцы", "officeId": 126, "id": 780531, "cargoType": 1, "isDeleting": False},
    {"name": "Основной склад", "officeId": 735, "id": 895977, "cargoType": 1, "isDeleting": False},
]


def cards_payload(rows, limit=100):
    """Строит ответ /content/v2/get/cards/list одной страницей.

    Строка rows: (nmID, chrtID, skus) или (nmID, chrtID, skus, vendorCode) или
    (nmID, chrtID, skus, vendorCode, needKiz) — артикул и признак маркировки нужны для
    тестов Честного знака.
    """
    cards = []
    for row in rows:
        nm, chrt, skus = row[0], row[1], row[2]
        vendor = row[3] if len(row) > 3 else f"ART-{nm}"
        need_kiz = bool(row[4]) if len(row) > 4 else False
        cards.append(
            {
                "nmID": nm,
                "vendorCode": vendor,
                "needKiz": need_kiz,
                "kizMarked": False,
                "sizes": [{"chrtID": chrt, "techSize": "M", "wbSize": "46", "skus": list(skus)}],
            }
        )
    cursor = {"total": len(cards)}
    if cards:
        cursor["updatedAt"] = "2026-12-06T00:00:00Z"
        cursor["nmID"] = cards[-1]["nmID"]
    return {"cards": cards, "cursor": cursor}


def json_response(request: httpx.Request, payload, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=payload, headers={"x-ratelimit-remaining": "99"})


class ScriptedAPI:
    """Маршрутизатор ответов стенда: регистрируем (метод, путь) -> обработчик или список ответов."""

    def __init__(self, warehouses=None, cards=None):
        self.calls: list[dict] = []
        self.warehouses = warehouses if warehouses is not None else WAREHOUSES
        self.cards = cards or []
        self.stocks: dict[int, int] = {}
        # Остатки по складам раздельно: один chrtId на двух складах имеет разные количества.
        # Если словарь пуст, тесты работают через прежний self.stocks (обратная совместимость).
        self.stocks_by_wh: dict[int, dict[int, int]] = {}
        self.empty_stock_response = False
        self.put_scripts: list = []
        self.get_stocks_responses: list = []
        self.fail_next_put: int | None = None
        # Методы поставок на учебном стенде отсутствуют (см. README §11): по умолчанию играем
        # ровно то, что показал зонд — 405 Allow: POST на списке и 404 «path not found» на rest.
        self.supply_methods_exist = False

    def warehouse_stocks(self, warehouse_id: int) -> dict[int, int]:
        if not self.stocks_by_wh:
            return self.stocks
        return self.stocks_by_wh.setdefault(int(warehouse_id), {})

    def handler(self):
        def _wh_of(path: str) -> int:
            tail = path.rstrip("/").rsplit("/", 1)[-1]
            try:
                return int(tail)
            except ValueError:
                return 0

        def _handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode()) if request.content else {}
            self.calls.append({"method": request.method, "url": str(request.url), "body": body})
            path = request.url.path
            if path == "/api/v3/warehouses":
                return json_response(request, self.warehouses)
            if path == "/content/v2/get/cards/list":
                return json_response(request, cards_payload(self.cards))
            if path.startswith("/api/v3/supplies"):
                if not self.supply_methods_exist:
                    if path == "/api/v3/supplies" and request.method == "GET":
                        return httpx.Response(405, json={"title": "Method Not Allowed"},
                                              headers={"Allow": "POST"})
                    return httpx.Response(404, json={"title": "Not Found", "detail": "path not found"})
                if request.method == "POST" and path == "/api/v3/supplies":
                    return json_response(request, {"id": "WB-GI-TEST-1"}, status=201)
                return json_response(request, {})
            if path.startswith("/api/v3/stocks/"):
                wh = _wh_of(path)
                store = self.warehouse_stocks(wh)
                if request.method == "POST":
                    if self.get_stocks_responses:
                        payload = self.get_stocks_responses.pop(0)
                        if isinstance(payload, int):
                            return httpx.Response(payload, json={"title": "boom"})
                    if self.empty_stock_response:
                        return json_response(request, {"stocks": []})
                    ids = body.get("chrtIds", [])
                    return json_response(request, {"stocks": [{"chrtId": c, "amount": store.get(c, 0)} for c in ids]})
                if request.method == "PUT":
                    if self.put_scripts:
                        outcome = self.put_scripts.pop(0)
                        if callable(outcome):
                            return outcome(request, body)
                        if isinstance(outcome, int):
                            return httpx.Response(outcome, json={"title": "error", "code": "Scripted"})
                        for item in body.get("stocks", []):
                            store[int(item["chrtId"])] = int(item["amount"])
                        return json_response(request, outcome)
                    for item in body.get("stocks", []):
                        store[int(item["chrtId"])] = int(item["amount"])
                    return json_response(request, {})
            return httpx.Response(404, json={"title": "not found", "path": path})

        return _handler

    def sent_stocks(self) -> list[dict]:
        """Все позиции, реально отправленные на склад через PUT, одним списком."""
        out = []
        for call in self.calls:
            if call["method"] == "PUT" and "/api/v3/stocks/" in call["url"]:
                out.extend(call["body"].get("stocks", []))
        return out

    def sent_by_warehouse(self) -> dict[int, dict[int, int]]:
        """Что и на какой склад ушло: warehouseId -> {chrtId: amount}."""
        out: dict[int, dict[int, int]] = {}
        for call in self.calls:
            if call["method"] != "PUT" or "/api/v3/stocks/" not in call["url"]:
                continue
            tail = call["url"].split("?")[0].rstrip("/").rsplit("/", 1)[-1]
            try:
                wh = int(tail)
            except ValueError:
                wh = 0
            bucket = out.setdefault(wh, {})
            for item in call["body"].get("stocks", []):
                bucket[int(item["chrtId"])] = int(item["amount"])
        return out

"""Тесты краевых случаев, найденных при проверке на реальном стенде.

Каждый тест закрепляет конкретное исправление:
  * пустой склад — это успешное чтение, а не отказ (иначе локальный снимок подменяет
    реальный ноль и остатки перестают отправляться -> оверселл);
  * 429/5xx не должен дробить батч на тысячу запросов;
  * файл, который существует, но не читается (блокируется складской программой),
    не должен обнулять склад: проход пропускается целиком;
  * отсутствие файла обнуляет склад сразу (буква ТЗ, пункт 5);
  * бюджет запросов на проход;
  * WB_BATCH_SIZE=1 (буквальный режим «каждый товар отдельным запросом») и --full.
"""
from __future__ import annotations

import pytest

from app.csv_parser import Snapshot
from app.sync_service import MODE_RESET, MODE_SKIP, STATUS_ERROR, STATUS_OK, STATUS_WAIT_RESET
from conftest import ScriptedAPI, make_service

CARDS = [
    (100, 1001, ["2000000000001"]),
    (101, 1002, ["2000000000002"]),
    (102, 1003, ["2000000000003"]),
]


def write_csv(settings, rows):
    settings.stocks_csv_path.write_text(
        "баркод;остаток\n" + "".join(f"{b};{a}\n" for b, a in rows), encoding="utf-8"
    )


def service_for(settings, store, audit, api):
    return make_service(settings, api.handler(), store, audit)


def sent_map(api) -> dict[int, int]:
    return {item["chrtId"]: item["amount"] for item in api.sent_stocks()}


@pytest.mark.asyncio
async def test_empty_warehouse_is_not_treated_as_read_failure(settings, store, audit):
    """Склад пуст (WB вернул 200 и []) — значит остатки надо отправить заново, а не верить снимку."""
    api = ScriptedAPI(cards=CARDS)
    api.stocks = {1001: 0, 1002: 0, 1003: 0}
    write_csv(settings, [("2000000000001", 7)])
    service = service_for(settings, store, audit, api)

    first = await service.run_pass("test")
    assert first.status == STATUS_OK and sent_map(api) == {1001: 7}
    assert store.snapshot_for(895977).get(1001) == 7
    assert store.snapshot_for(780531) == {}, "снимок другого склада не должен заполняться"

    # Склад опустел: WB отвечает 200 с пустым списком. Снимок говорит «мы уже отправили 7»,
    # но реальность важнее — позицию обязано отправить снова.
    api.empty_stock_response = True
    api.stocks = {}
    second = await service.run_pass("test")

    assert second.status == STATUS_OK
    assert second.counters["stocks_read"] == 0
    last_put = [c for c in api.calls if c["method"] == "PUT"][-1]
    assert {i["chrtId"]: i["amount"] for i in last_put["body"]["stocks"]} == {1001: 7}, (
        "пустой склад не должен маскироваться под «без изменений»"
    )


@pytest.mark.asyncio
async def test_rate_limited_batch_is_not_split_into_single_requests(settings, store, audit):
    """429 на батче: первая попытка + 3 ретрая и всё, без дробления на 1000 запросов."""
    settings.batch_size = 3
    api = ScriptedAPI(cards=CARDS)
    api.stocks = {1001: 0, 1002: 0, 1003: 0}
    api.put_scripts = [429, 429, 429, 429]
    write_csv(settings, [("2000000000001", 1), ("2000000000002", 2), ("2000000000003", 3)])
    service = service_for(settings, store, audit, api)

    report = await service.run_pass("test")

    puts = [c for c in api.calls if c["method"] == "PUT"]
    assert len(puts) == 4, "четыре попытки одного батча и ни одного дробления"
    assert all(len(c["body"]["stocks"]) == 3 for c in puts), "батч при 429 не дробится"
    assert report.counters["failed"] == 3
    assert {e["status"] for e in report.errors} == {429}
    assert store.pending_count() == 3, "весь батч ждёт следующего прохода"


@pytest.mark.asyncio
async def test_locked_file_skips_pass_and_never_zeroes(settings, store, audit, monkeypatch):
    """Файл существует, но не читается: ни одного запроса на запись, статус error, склад цел."""
    api = ScriptedAPI(cards=CARDS)
    api.stocks = {1001: 5, 1002: 5, 1003: 5}
    write_csv(settings, [("2000000000001", 9)])
    service = service_for(settings, store, audit, api)

    locked = Snapshot(
        path=str(settings.stocks_csv_path),
        exists=True,
        empty=True,
        blocked=True,
        size=17,
        error="файл занят другим процессом",
    )
    monkeypatch.setattr("app.sync_service.read_csv_file", lambda *a, **k: locked)

    report = await service.run_pass("test")

    assert report.mode == MODE_SKIP
    assert report.status == STATUS_ERROR
    assert api.sent_stocks() == [], "из-за блокировки файла обнулять склад нельзя"
    assert [c["method"] for c in api.calls if c["method"] == "PUT"] == []
    assert any(i["kind"] == "CSV_LOCKED" for i in report.issues)
    assert "не менялись" in report.message


@pytest.mark.asyncio
async def test_missing_file_zeroes_immediately_without_confirmation(settings, store, audit):
    """Пункт 5 ТЗ по умолчанию: файла нет -> обнуляем сразу, без остановки и без gate."""
    settings.auto_confirm_reset = True
    api = ScriptedAPI(cards=CARDS)
    api.stocks = {1001: 5, 1002: 6, 1003: 7}
    service = service_for(settings, store, audit, api)

    report = await service.run_pass("test")

    assert report.mode == MODE_RESET
    assert report.status == STATUS_OK
    assert report.gate == {}, "подтверждение здесь не требуется"
    assert sent_map(api) == {1001: 0, 1002: 0, 1003: 0}


@pytest.mark.asyncio
async def test_request_budget_stops_pass_and_queues_the_rest(settings, store, audit):
    """Бюджет запросов на проход: при исчерпании остаток уходит в очередь, а не долбит API."""
    settings.batch_size = 1
    settings.max_requests_per_pass = 2
    api = ScriptedAPI(cards=CARDS)
    api.stocks = {1001: 0, 1002: 0, 1003: 0}
    write_csv(settings, [("2000000000001", 1), ("2000000000002", 2), ("2000000000003", 3)])
    service = service_for(settings, store, audit, api)

    report = await service.run_pass("test")

    puts = [c for c in api.calls if c["method"] == "PUT"]
    assert len(puts) == 2, "ровно бюджет запросов на отправку"
    assert report.counters["updated"] == 2
    assert report.counters["failed"] == 1
    assert report.errors[0]["code"] == "REQUEST_BUDGET_EXCEEDED"
    assert store.pending_count() == 1


@pytest.mark.asyncio
async def test_batch_size_one_sends_every_item_separately(settings, store, audit):
    """WB_BATCH_SIZE=1 возвращает буквальный режим ТЗ «каждый товар отдельным запросом»."""
    settings.batch_size = 1
    api = ScriptedAPI(cards=CARDS)
    api.stocks = {1001: 0, 1002: 0, 1003: 0}
    write_csv(settings, [("2000000000001", 1), ("2000000000002", 2), ("2000000000003", 3)])
    service = service_for(settings, store, audit, api)

    report = await service.run_pass("test")

    puts = [c for c in api.calls if c["method"] == "PUT"]
    assert len(puts) == 3
    assert all(len(c["body"]["stocks"]) == 1 for c in puts)
    assert sent_map(api) == {1001: 1, 1002: 2, 1003: 3}
    assert report.counters["updated"] == 3


@pytest.mark.asyncio
async def test_full_mode_rechecks_every_size(settings, store, audit):
    """--full отправляет весь ассортимент, даже когда дельта пуста."""
    api = ScriptedAPI(cards=CARDS)
    api.stocks = {1001: 7, 1002: 3, 1003: 0}
    write_csv(settings, [("2000000000001", 7), ("2000000000002", 3)])
    service = service_for(settings, store, audit, api)

    delta = await service.run_pass("test")
    assert delta.status == STATUS_OK
    assert delta.counters["planned"] == 0 and sent_map(api) == {}, "дельты нет"

    api.calls.clear()
    full = await service.run_pass("test", force_full=True)

    last_put = [c for c in api.calls if c["method"] == "PUT"][-1]
    assert full.status == STATUS_OK
    assert full.counters["unchanged"] == 0, "режим full не верит дельте"
    # Ненолевые позиции ушли на WB заново; 1003 с нулём и без записи на складе отправлять некуда
    assert {i["chrtId"]: i["amount"] for i in last_put["body"]["stocks"]} == {1001: 7, 1002: 3}


@pytest.mark.asyncio
async def test_shrink_zeroes_immediately_when_auto_confirm_is_on(settings, store, audit):
    """Усыхание выгрузки в проде тоже не останавливает сервис, но остаётся видимым в отчёте."""
    settings.auto_confirm_reset = True
    api = ScriptedAPI(cards=CARDS)
    api.stocks = {1001: 1, 1002: 1, 1003: 1}
    service = service_for(settings, store, audit, api)

    write_csv(settings, [("2000000000001", 5), ("2000000000002", 5), ("2000000000003", 5)])
    first = await service.run_pass("test")
    assert first.status == STATUS_OK and first.counters["covered"] == 3

    api.calls.clear()
    write_csv(settings, [("2000000000001", 9)])
    second = await service.run_pass("test")

    assert second.mode == "shrink_guard"
    assert second.status == STATUS_OK, "без остановки: остатки остаются актуальными"
    assert any(i["kind"] == "SHRINK_DETECTED" for i in second.issues)
    assert sent_map(api) == {1001: 9, 1002: 0, 1003: 0}


@pytest.mark.asyncio
async def test_confirmation_still_required_when_auto_confirm_is_off(settings, store, audit):
    """AUTO_CONFIRM_RESET=false возвращает охрану: обнуление ждёт подтверждения оператора."""
    settings.auto_confirm_reset = False
    api = ScriptedAPI(cards=CARDS)
    api.stocks = {1001: 5, 1002: 6, 1003: 7}
    service = service_for(settings, store, audit, api)

    first = await service.run_pass("test")
    assert first.status == STATUS_WAIT_RESET
    assert api.sent_stocks() == []

    second = await service.confirm_reset()
    assert second["status"] == STATUS_OK
    assert sent_map(api) == {1001: 0, 1002: 0, 1003: 0}

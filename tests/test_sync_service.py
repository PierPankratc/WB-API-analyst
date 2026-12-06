"""Тесты оркестратора: дельта, батчи, ретраи, изоляция ошибок, обнуление, ожидание подтверждения."""
from __future__ import annotations

import json

import httpx
import pytest

from app.sync_service import (
    MODE_RESET,
    MODE_SHRINK,
    STATUS_OK,
    STATUS_PARTIAL,
    STATUS_WAIT_RESET,
    STATUS_WAIT_WAREHOUSE,
)
from conftest import ScriptedAPI, make_service

CARDS = [
    (100, 1001, ["2000000000001"]),
    (101, 1002, ["2000000000002"]),
    (102, 1003, ["2000000000003"]),
    (103, 1004, ["2000000000004", "2000000000044"]),
]


def write_csv(settings, rows):
    settings.stocks_csv_path.write_text(
        "баркод;остаток\n" + "".join(f"{b};{a}\n" for b, a in rows), encoding="utf-8"
    )


def service_for(settings, store, audit, api):
    return make_service(settings, api.handler(), store, audit)


def error_response(status: int, code: str) -> httpx.Response:
    return httpx.Response(status, json={"code": code, "message": "scripted"})


def ok_response(payload) -> httpx.Response:
    return httpx.Response(200, json=payload, headers={"x-ratelimit-remaining": "99"})


def sent_map(api) -> dict[int, int]:
    return {item["chrtId"]: item["amount"] for item in api.sent_stocks()}


@pytest.mark.asyncio
async def test_sends_only_differences(settings, store, audit):
    api = ScriptedAPI(cards=CARDS)
    api.stocks = {1001: 5, 1002: 0, 1003: 0, 1004: 0}
    write_csv(settings, [("2000000000001", 5), ("2000000000002", 7), ("2000000000003", 0)])
    service = service_for(settings, store, audit, api)

    report = await service.run_pass("test")

    assert report.status == STATUS_OK
    assert sent_map(api) == {1002: 7}, "совпадающие остатки отправлять не нужно"
    assert report.counters["updated"] == 1
    assert report.counters["unchanged"] + report.counters["absent_zero"] == 3


@pytest.mark.asyncio
async def test_sizes_absent_from_export_are_zeroed(settings, store, audit):
    api = ScriptedAPI(cards=CARDS)
    api.stocks = {1001: 9, 1002: 9, 1003: 9, 1004: 9}
    write_csv(settings, [("2000000000001", 4)])
    service = service_for(settings, store, audit, api)

    report = await service.run_pass("test")

    assert sent_map(api) == {1001: 4, 1002: 0, 1003: 0, 1004: 0}
    assert report.counters["updated"] == 4
    assert any(i["kind"] == "NOT_IN_EXPORT" for i in report.issues)


@pytest.mark.asyncio
async def test_dirty_values_go_as_zero_and_floor(settings, store, audit):
    api = ScriptedAPI(cards=[(1, 1001, ["111"]), (2, 1002, ["222"]), (3, 1003, ["333"])])
    api.stocks = {1001: 50, 1002: 50, 1003: 50}
    settings.stocks_csv_path.write_text("баркод;остаток\n111;н/д\n222;-8\n333;12,5\n", encoding="utf-8")
    service = service_for(settings, store, audit, api)

    await service.run_pass("test")

    assert sent_map(api) == {1001: 0, 1002: 0, 1003: 12}


@pytest.mark.asyncio
async def test_unknown_barcode_is_reported_and_not_sent(settings, store, audit):
    api = ScriptedAPI(cards=CARDS)
    api.stocks = {1001: 5, 1002: 5, 1003: 5, 1004: 5}
    write_csv(settings, [("2000000000001", 5), ("9999999999999", 10)])
    service = service_for(settings, store, audit, api)

    report = await service.run_pass("test")

    assert 1001 not in sent_map(api)
    bad = [i for i in report.issues if i["kind"] == "SKU_NOT_IN_CATALOG"]
    assert bad and bad[0]["barcode"] == "9999999999999"


@pytest.mark.asyncio
async def test_multi_sku_size_with_different_amounts_zeroes(settings, store, audit):
    api = ScriptedAPI(cards=[CARDS[3]])
    api.stocks = {1004: 3}
    write_csv(settings, [("2000000000004", 10), ("2000000000044", 20)])
    service = service_for(settings, store, audit, api)

    report = await service.run_pass("test")

    assert sent_map(api) == {1004: 0}
    assert any(i["kind"] == "CHRT_CONFLICT" for i in report.issues)


@pytest.mark.asyncio
@pytest.mark.parametrize("policy,expected", [("zero", 0), ("min", 10), ("max", 20)])
async def test_conflict_policy_is_configurable(settings, store, audit, policy, expected):
    """CONFLICT_POLICY=zero|min|max: что слать, когда у одного размера два баркода с разными остатками."""
    settings.conflict_policy = policy
    api = ScriptedAPI(cards=[CARDS[3]])
    api.stocks = {1004: 99}
    write_csv(settings, [("2000000000004", 10), ("2000000000044", 20)])
    service = service_for(settings, store, audit, api)

    report = await service.run_pass("test")

    assert sent_map(api) == {1004: expected}
    conflict = [i for i in report.issues if i["kind"] == "CHRT_CONFLICT"][0]
    assert conflict["applied"] == expected and policy in conflict["message"]



@pytest.mark.asyncio
async def test_retries_until_success(settings, store, audit):
    api = ScriptedAPI(cards=CARDS)
    api.stocks = {1001: 0, 1002: 0, 1003: 0, 1004: 0}
    api.put_scripts = [429, 500, {}]
    write_csv(settings, [("2000000000001", 3)])
    service = service_for(settings, store, audit, api)

    report = await service.run_pass("test")

    puts = [c for c in api.calls if c["method"] == "PUT"]
    assert len(puts) == 3, "первая попытка + два ретрая"
    assert report.status == STATUS_OK
    assert api.stocks[1001] == 3
    assert report.counters["retries"] == 2


@pytest.mark.asyncio
async def test_error_fixed_after_three_retries_and_put_into_queue(settings, store, audit):
    api = ScriptedAPI(cards=CARDS)
    api.stocks = {1001: 0, 1002: 0, 1003: 0, 1004: 0}
    api.put_scripts = [500, 500, 500, 500]
    write_csv(settings, [("2000000000001", 3)])
    service = service_for(settings, store, audit, api)

    report = await service.run_pass("test")

    puts = [c for c in api.calls if c["method"] == "PUT"]
    assert len(puts) == 4, "первая попытка + ровно 3 ретрая, дальше ошибку фиксируем"
    assert report.status == STATUS_PARTIAL
    assert report.counters["failed"] == 1
    assert report.errors[0]["attempts"] == 4
    assert report.errors[0]["status"] == 500
    pending = store.pending_all()
    assert pending and pending[0]["chrt_id"] == 1001 and pending[0]["attempts"] == 1
    assert "500" in audit.path.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_queued_failure_repeats_in_next_pass(settings, store, audit):
    api = ScriptedAPI(cards=CARDS)
    api.stocks = {1001: 0, 1002: 0, 1003: 0, 1004: 0}
    api.put_scripts = [500, 500, 500, 500]
    write_csv(settings, [("2000000000001", 3)])
    service = service_for(settings, store, audit, api)
    await service.run_pass("test")
    assert store.pending_count() == 1

    # Выгрузка та же, расхождения по дельте нет — но позиция из очереди обязана уйти снова
    report = await service.run_pass("test")

    assert report.status == STATUS_OK
    assert store.pending_count() == 0
    assert api.stocks[1001] == 3


@pytest.mark.asyncio
async def test_batch_split_isolates_the_bad_position(settings, store, audit):
    settings.batch_size = 6
    api = ScriptedAPI(cards=[(i, 1000 + i, [f"20000000000{i:02d}"]) for i in range(1, 7)])
    api.stocks = {1000 + i: 0 for i in range(1, 7)}
    poison = 1004

    def scripted(request, body):
        ids = [item["chrtId"] for item in body["stocks"]]
        if len(ids) > 1:
            return error_response(400, "IncorrectRequestBody")
        if ids[0] == poison:
            return error_response(409, "CargoRestrictionError")
        api.stocks[ids[0]] = body["stocks"][0]["amount"]
        return ok_response({})

    api.put_scripts = [scripted] * 20
    write_csv(settings, [(f"20000000000{i:02d}", i) for i in range(1, 7)])
    service = service_for(settings, store, audit, api)

    report = await service.run_pass("test")

    assert report.counters["updated"] == 5, "пять здоровых позиций обязаны пройти"
    assert report.counters["failed"] == 1
    assert report.errors[0]["chrt_id"] == poison
    assert report.errors[0]["code"] == "CargoRestrictionError"
    assert api.stocks[1001] == 1 and api.stocks[1006] == 6


@pytest.mark.asyncio
async def test_partial_rejection_inside_200_response(settings, store, audit):
    settings.batch_size = 6
    api = ScriptedAPI(cards=[(i, 1000 + i, [f"20000000000{i:02d}"]) for i in range(1, 7)])
    api.stocks = {1000 + i: 0 for i in range(1, 7)}

    def scripted(request, body):
        ids = [item["chrtId"] for item in body["stocks"]]
        if len(ids) > 1:
            return ok_response({"errors": {"stocks": [{"chrtId": 1003, "message": "остаток запрещён"}]}})
        if ids[0] == 1003:
            return error_response(409, "CargoRestrictionError")
        api.stocks[ids[0]] = body["stocks"][0]["amount"]
        return ok_response({})

    api.put_scripts = [scripted] * 20
    write_csv(settings, [(f"20000000000{i:02d}", i) for i in range(1, 7)])
    service = service_for(settings, store, audit, api)

    report = await service.run_pass("test")

    assert report.counters["updated"] == 5
    assert report.errors[0]["chrt_id"] == 1003
    assert api.stocks[1003] == 0


@pytest.mark.asyncio
async def test_missing_file_waits_for_confirmation_then_zeroes_everything(settings, store, audit):
    api = ScriptedAPI(cards=CARDS)
    api.stocks = {1001: 5, 1002: 6, 1003: 7, 1004: 8}
    service = service_for(settings, store, audit, api)

    first = await service.run_pass("test")
    assert first.status == STATUS_WAIT_RESET
    assert first.gate["type"] == STATUS_WAIT_RESET
    assert first.mode == MODE_RESET
    assert api.sent_stocks() == [], "до подтверждения оператора обнулять склад нельзя"

    second = await service.confirm_reset()
    assert second["status"] == STATUS_OK
    assert second["mode"] == MODE_RESET
    assert sent_map(api) == {1001: 0, 1002: 0, 1003: 0, 1004: 0}


@pytest.mark.asyncio
async def test_empty_file_also_resets(settings, store, audit):
    api = ScriptedAPI(cards=CARDS)
    api.stocks = {1001: 5, 1002: 6, 1003: 7, 1004: 8}
    settings.stocks_csv_path.write_bytes(b"")
    settings.auto_confirm_reset = True
    service = service_for(settings, store, audit, api)

    report = await service.run_pass("test")

    assert report.status == STATUS_OK
    assert sent_map(api) == {1001: 0, 1002: 0, 1003: 0, 1004: 0}


@pytest.mark.asyncio
async def test_shrink_of_export_triggers_confirmation(settings, store, audit):
    api = ScriptedAPI(cards=CARDS)
    api.stocks = {1001: 1, 1002: 1, 1003: 1, 1004: 1}
    service = service_for(settings, store, audit, api)

    # Первый проход: выгрузка покрывает все 4 размера — это обычная картина, gate не срабатывает
    write_csv(settings, [("2000000000001", 5), ("2000000000002", 5), ("2000000000003", 5), ("2000000000004", 5)])
    first = await service.run_pass("test")
    assert first.status == STATUS_OK
    assert first.counters["covered"] == 4

    # Второй проход: складская программа выгрузила огрызок (1 размер из 4) — останавливаемся
    write_csv(settings, [("2000000000001", 9)])
    second = await service.run_pass("test")

    assert second.mode == MODE_SHRINK
    assert second.status == STATUS_WAIT_RESET
    assert second.gate["prev_covered"] == 4 and second.gate["covered"] == 1
    assert "резко усохла" in second.gate["message"]
    assert api.sent_stocks()[-4:] and all(
        item["amount"] == 5 for item in api.sent_stocks()[:4]
    ), "второй проход не должен ничего отправить до подтверждения"

    # Подтвердили — ушли и непокрытые размеры (в ноль), и изменившийся покрытый
    third = await service.confirm_reset()
    assert third["status"] == STATUS_OK
    assert {i["chrtId"]: i["amount"] for i in api.sent_stocks()[4:]} == {1001: 9, 1002: 0, 1003: 0, 1004: 0}


@pytest.mark.asyncio
async def test_two_warehouses_stop_until_operator_confirms(settings, store, audit):
    settings.warehouse_id = None
    api = ScriptedAPI(cards=CARDS)
    api.stocks = {1001: 0, 1002: 0, 1003: 0, 1004: 0}
    write_csv(settings, [("2000000000001", 5)])
    service = service_for(settings, store, audit, api)

    first = await service.run_pass("test")
    assert first.status == STATUS_WAIT_WAREHOUSE
    assert {w["id"] for w in first.gate["warehouses"]} == {780531, 895977}
    assert api.sent_stocks() == []

    second = await service.confirm_warehouse(895977)
    assert second["status"] == STATUS_OK
    assert second["counters"]["warehouse_id"] == 895977
    assert store.kv_get("warehouse_confirmed")["id"] == 895977


@pytest.mark.asyncio
async def test_single_warehouse_is_selected_automatically(settings, store, audit):
    settings.warehouse_id = None
    api = ScriptedAPI(warehouses=[{"name": "Единственный", "officeId": 1, "id": 424242}], cards=CARDS)
    api.stocks = {1001: 0, 1002: 0, 1003: 0, 1004: 0}
    write_csv(settings, [("2000000000001", 5)])
    service = service_for(settings, store, audit, api)

    report = await service.run_pass("test")

    assert report.status == STATUS_OK
    assert report.counters["warehouse_id"] == 424242


@pytest.mark.asyncio
async def test_audit_log_keeps_full_request_and_response(settings, store, audit):
    api = ScriptedAPI(cards=CARDS)
    api.stocks = {1001: 0, 1002: 0, 1003: 0, 1004: 0}
    write_csv(settings, [("2000000000001", 3)])
    service = service_for(settings, store, audit, api)

    await service.run_pass("test")

    lines = [json.loads(ln) for ln in audit.path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    req = [l for l in lines if l["kind"] == "request" and l["op"] == "stocks.update"]
    resp = [l for l in lines if l["kind"] == "response" and l["op"] == "stocks.update"]
    assert req and resp
    assert req[0]["body"] == {"stocks": [{"chrtId": 1001, "amount": 3}]}
    assert resp[0]["status"] == 200
    assert resp[0]["elapsed_ms"] >= 0
    assert "TEST-TOKEN" not in json.dumps(lines), "токен не должен светиться в логах"
    assert "***masked" in json.dumps(req[0]["headers"])


@pytest.mark.asyncio
async def test_delta_falls_back_to_local_snapshot_when_read_fails(settings, store, audit):
    api = ScriptedAPI(cards=CARDS)
    api.stocks = {1001: 0, 1002: 0, 1003: 0, 1004: 0}
    write_csv(settings, [("2000000000001", 3)])
    service = service_for(settings, store, audit, api)
    await service.run_pass("test")  # снимок: 1001 -> 3

    api.get_stocks_responses = [503, 503, 503, 503]
    write_csv(settings, [("2000000000001", 3), ("2000000000002", 4)])
    report = await service.run_pass("test")

    assert any(i["kind"] == "STOCKS_READ_FAILED" for i in report.issues)
    last_puts = [c for c in api.calls if c["method"] == "PUT"][-1]
    assert {i["chrtId"]: i["amount"] for i in last_puts["body"]["stocks"]} == {1002: 4}


@pytest.mark.asyncio
async def test_history_is_saved_for_the_monitoring_page(settings, store, audit):
    api = ScriptedAPI(cards=CARDS)
    api.stocks = {1001: 0, 1002: 0, 1003: 0, 1004: 0}
    write_csv(settings, [("2000000000001", 3)])
    service = service_for(settings, store, audit, api)

    await service.run_pass("test")

    run = store.latest_run()
    assert run["status"] == STATUS_OK and run["updated"] == 1
    assert json.loads(run["issues"])
    snap = service.status_snapshot()
    assert snap["store_stats"]["catalog_count"] == 4
    assert snap["runs"][0]["id"] == run["id"]
    masked = snap["settings"]["token"]
    assert masked.startswith("TEST-TOK") and "…" in masked and "27 симв" in masked
    assert "TEST-TOKEN-0123456789abcdef" not in json.dumps(snap, ensure_ascii=False), "токен не должен утекать"



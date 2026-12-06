"""Тесты страницы мониторинга и HTTP-API (требование 8 ТЗ)."""
from __future__ import annotations

import asyncio
import logging

import pytest
from fastapi.testclient import TestClient

from app.dashboard import render_dashboard
from app.runtime import Runtime
from app.sync_service import Scheduler
from app.web import create_app
from conftest import ScriptedAPI, make_service

CARDS = [(100, 1001, ["2000000000001"]), (101, 1002, ["2000000000002"])]


def build_runtime(settings, store, audit, api):
    service = make_service(settings, api.handler(), store, audit)
    logger = logging.getLogger("wbstocks.test")
    logger.setLevel(logging.CRITICAL)
    scheduler = Scheduler(service, logger)
    return Runtime(settings, store, audit, service.client, service, scheduler, logger)


def write_csv(settings, rows):
    settings.stocks_csv_path.write_text(
        "баркод;остаток\n" + "".join(f"{b};{a}\n" for b, a in rows), encoding="utf-8"
    )


def test_dashboard_shows_last_pass_counters_and_problems(settings, store, audit):
    api = ScriptedAPI(cards=CARDS)
    api.stocks = {1001: 0, 1002: 4}
    write_csv(settings, [("2000000000001", 9), ("9999999999999", 1)])
    rt = build_runtime(settings, store, audit, api)

    asyncio.run(rt.service.run_pass("test"))
    html = render_dashboard(rt.service.status_snapshot())

    assert "Сервис остатков Wildberries" in html
    assert "Сводка" in html and "Что не прошло" in html
    assert "Проблемы данных в выгрузке" in html
    assert "SKU_NOT_IN_CATALOG" in html, "баркод без карточки должен быть виден на странице"
    assert "NOT_IN_EXPORT" in html
    assert "История проходов" in html
    assert "marketplace-api.essentq.ru" in html
    assert "TEST-TOKEN-0123456789abcdef" not in html, "токен на странице не показывается целиком"


def test_dashboard_renders_confirmation_gate(settings, store, audit):
    api = ScriptedAPI(cards=CARDS)
    settings.warehouse_id = None
    rt = build_runtime(settings, store, audit, api)

    import asyncio

    asyncio.run(rt.service.run_pass("test"))
    html = render_dashboard(rt.service.status_snapshot())

    assert "Нужно подтверждение" in html
    assert "/actions/warehouse" in html
    assert "Склад Люберцы" in html and "Основной склад" in html


def test_http_api_and_page(settings, store, audit):
    api = ScriptedAPI(cards=CARDS)
    api.stocks = {1001: 0, 1002: 0}
    write_csv(settings, [("2000000000001", 5), ("2000000000002", 6)])
    rt = build_runtime(settings, store, audit, api)

    with TestClient(create_app(rt)) as client:
        page = client.get("/")
        assert page.status_code == 200
        assert "Сервис остатков Wildberries" in page.text

        health = client.get("/health").json()
        assert health["status"] in ("ok", "waiting_confirmation")

        status = client.get("/api/status").json()
        assert status["store_stats"]["catalog_count"] == 2
        assert status["settings"]["batch_size"] == 1000

        runs = client.get("/api/runs?limit=5").json()["runs"]
        assert runs, "планировщик уже сделал стартовый проход"

        audit_tail = client.get("/api/audit?limit=10").json()["entries"]
        assert audit_tail and "url" in audit_tail[0]

        forced = client.post("/api/run?full=1").json()
        assert forced["status"] in ("ok", "ok_with_errors")
        assert forced["counters"]["updated"] >= 0

        redirect = client.post("/actions/run")
        assert redirect.status_code in (200, 303)

        pending = client.get("/api/pending").json()
        assert pending["count"] == 0


def test_warehouse_confirmation_through_form(settings, store, audit):
    api = ScriptedAPI(cards=CARDS)
    api.stocks = {1001: 0, 1002: 0}
    settings.warehouse_id = None
    write_csv(settings, [("2000000000001", 5)])
    rt = build_runtime(settings, store, audit, api)

    import asyncio

    first = asyncio.run(rt.service.run_pass("test"))
    assert first.status == "awaiting_warehouse_confirmation"

    with TestClient(create_app(rt)) as client:
        client.post("/actions/warehouse", data={"warehouse_id": "895977"})
        snap = rt.service.status_snapshot()
    assert snap["warehouse_confirmed"]["id"] == 895977
    assert snap["last_report"]["status"] in ("ok", "ok_with_errors")

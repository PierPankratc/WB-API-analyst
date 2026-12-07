"""FastAPI-приложение: страница мониторинга (требование 8 ТЗ) и JSON-API управления.

Маршруты:
  GET  /                    — дашборд: когда был последний проход, сколько обновлено, что не прошло
  GET  /health              — короткий статус для мониторинга/проверки
  GET  /api/status          — полное состояние сервиса в JSON
  GET  /api/runs            — история проходов
  GET  /api/audit           — хвост полного лога запросов/ответов WB
  GET  /api/pending         — очередь непроведённых обновлений (по складам)
  GET  /api/supply          — план поставки маркированных товаров (?create=1 — создать поставку)
  POST /api/run             — запустить проход немедленно (?full=1 — сверять всё, а не дельту)
  POST /actions/warehouse   — подтвердить выбор склада (форма warehouse_id)
  POST /actions/warehouse-link — привязать имя склада из колонки «склад» выгрузки к складу WB
                              (форма export_name + warehouse_id; нужно, когда появились новые склады)
  POST /actions/supply      — собрать поставку (создаёт её только при create=1 в форме)
  POST /actions/confirm-reset — разрешить обнуление склада
"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .dashboard import render_dashboard
from .runtime import Runtime, shutdown_runtime


def _parse_int_from_form(raw: bytes, field: str) -> int:
    """Разбирает обычную HTML-форму (application/x-www-form-urlencoded) без сторонних зависимостей.

    Так сервис не требует python-multipart: форма на странице мониторинга отправляется
    браузером как urlencoded, и этого достаточно.
    """
    raw_value = _parse_form(raw).get(field, "0") or "0"
    try:
        return int(raw_value)
    except (TypeError, ValueError):
        return 0


def _parse_form(raw: bytes) -> dict[str, str]:
    """Все поля формы одним словарём (строки уже развернуты и обрезаны по пробелам)."""
    import urllib.parse

    try:
        params = urllib.parse.parse_qs(raw.decode("utf-8", "replace"))
    except (UnicodeDecodeError, ValueError):
        return {}
    return {k: str(v[0]).strip() for k, v in params.items() if v}


def create_app(rt: Runtime) -> FastAPI:
    """Собирает приложение и привязывает к нему планировщик через lifespan."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.rt = rt
        rt.scheduler.start()
        rt.logger.info("WEB_UP http://%s:%s", rt.settings.web_host, rt.settings.web_port)
        try:
            yield
        finally:
            rt.logger.info("WEB_DOWN останавливаю планировщик")
            await rt.scheduler.stop()
            await shutdown_runtime(rt)

    app = FastAPI(title="Сервис остатков Wildberries (FBS)", version="1.0.0", lifespan=lifespan)

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return render_dashboard(rt.service.status_snapshot())

    @app.get("/health")
    def health() -> JSONResponse:
        snap = rt.service.status_snapshot()
        last = snap.get("latest_run") or {}
        status = "ok"
        if last.get("status") == "error":
            status = "degraded"
        elif str(last.get("status", "")).startswith("awaiting"):
            status = "waiting_confirmation"
        return JSONResponse(
            {
                "status": status,
                "running": snap["running"],
                "passes": snap["passes"],
                "last_run_status": last.get("status"),
                "last_run_finished_at": last.get("finished_at"),
                "gate": snap.get("gate"),
            }
        )

    @app.get("/api/status")
    def status() -> dict:
        return rt.service.status_snapshot()

    @app.get("/api/runs")
    def runs(limit: int = Query(20, ge=1, le=200)) -> dict:
        return {"runs": rt.store.runs(limit)}

    @app.get("/api/audit")
    def audit(limit: int = Query(30, ge=1, le=500), op: str | None = Query(None)) -> dict:
        entries = rt.audit.tail(limit)
        if op:
            entries = [e for e in entries if e.get("op") == op][:limit]
        return {"entries": entries, "count": len(entries)}

    @app.get("/api/pending")
    def pending() -> dict:
        rows = rt.store.pending_all()
        return {"count": len(rows), "items": rows}

    @app.get("/api/supply")
    async def supply(create: bool = Query(False)) -> dict:
        """План поставки по маркированным товарам (создание поставки — только явный create=1)."""
        return await rt.service.build_supply(create=create)

    @app.post("/api/run")
    async def run_now(full: bool = Query(False)) -> dict:
        return (await rt.service.run_now(force_full=full)).as_dict()

    @app.post("/actions/warehouse")
    async def action_warehouse(request: Request) -> RedirectResponse:
        warehouse_id = _parse_int_from_form(await request.body(), "warehouse_id")
        if not warehouse_id:
            rt.logger.error("ACTION_WAREHOUSE_BAD_ID")
        else:
            await rt.service.confirm_warehouse(warehouse_id)
        return RedirectResponse(url="/", status_code=303)

    @app.post("/actions/warehouse-link")
    async def action_warehouse_link(request: Request) -> RedirectResponse:
        """Привязка имени склада из колонки «склад» выгрузки к складу WB (решение оператора)."""
        form = _parse_form(await request.body())
        export_name = form.get("export_name", "")
        try:
            warehouse_id = int(form.get("warehouse_id", "0") or 0)
        except ValueError:
            warehouse_id = 0
        if not export_name or not warehouse_id:
            rt.logger.error("ACTION_LINK_BAD_INPUT export_name=%r warehouse_id=%r", export_name, warehouse_id)
        else:
            await rt.service.link_export_warehouse(export_name, warehouse_id)
        return RedirectResponse(url="/", status_code=303)

    @app.post("/actions/supply")
    async def action_supply(request: Request) -> dict:
        """Сборка поставки со страницы. Создаёт её только явный create=1."""
        form = _parse_form(await request.body())
        create = str(form.get("create", "")).lower() in {"1", "true", "on", "да"}
        return await rt.service.build_supply(create=create)

    @app.post("/actions/confirm-reset")
    async def action_confirm_reset() -> RedirectResponse:
        await rt.service.confirm_reset()
        return RedirectResponse(url="/", status_code=303)

    @app.post("/actions/run")
    async def action_run() -> RedirectResponse:
        await rt.service.run_now(force_full=False)
        return RedirectResponse(url="/", status_code=303)

    @app.post("/actions/run-full")
    async def action_run_full() -> RedirectResponse:
        await rt.service.run_now(force_full=True)
        return RedirectResponse(url="/", status_code=303)

    @app.exception_handler(Exception)
    async def on_error(request, exc) -> JSONResponse:  # noqa: ARG001
        rt.logger.exception("WEB_ERROR path=%s", request.url.path)
        return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=500)

    return app

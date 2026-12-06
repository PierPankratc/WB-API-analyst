"""Точка входа сервиса.

Запуск одной командой (см. README):
    python -m app.main                 # демон: веб-мониторинг + проход раз в минуту
    python -m app.main --once          # ровно один проход и выход (режим «Проверка»)
    python -m app.main --check         # диагностика без изменения данных (токен, склады, карточки)

Ключевые опции переопределяют .env и переменные окружения:
    --warehouse-id N   выбрать склад FBS явно (иначе: один склад — автоматически,
                       несколько — сервис остановится и будет ждать подтверждения)
    --confirm-reset    разрешить обнуление всего склада без веб-страницы
    --csv PATH         путь к выгрузке stocks.csv
    --interval SEC     период прохода
    --full             сверять и отправлять все размеры, а не только дельту
    --no-web           работать без веб-сервера (только планировщик)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

from .config import BASE_DIR, Settings, load_settings
from .csv_parser import read_csv_file
from .runtime import Runtime, create_runtime, shutdown_runtime
from .sync_service import STATUS_OK, STATUS_PARTIAL
from .wb_client import WBError
from .web import create_app

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_WAITING = 2
EXIT_CONFIG = 3


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="wb-stocks",
        description="Сервис передачи остатков со своего склада (FBS) в Wildberries.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--once", action="store_true", help="выполнить один проход и завершиться")
    p.add_argument("--check", action="store_true", help="только проверка доступа и данных, без записи остатков")
    p.add_argument("--full", action="store_true", help="сверять весь ассортимент, а не только дельту")
    p.add_argument("--confirm-reset", action="store_true", help="подтвердить обнуление склада (нет файла выгрузки)")
    p.add_argument("--no-web", action="store_true", help="не поднимать веб-сервер, только планировщик")
    p.add_argument("--warehouse-id", type=int, default=None, help="явно задать склад FBS")
    p.add_argument("--csv", default=None, help="путь к stocks.csv")
    p.add_argument("--interval", type=float, default=None, help="период прохода, секунд")
    p.add_argument("--port", type=int, default=None, help="порт веб-мониторинга")
    p.add_argument("--host", default=None, help="хост веб-мониторинга")
    p.add_argument("--token", default=None, help="токен продавца WB")
    p.add_argument("--env", default=None, help="путь к файлу .env")
    p.add_argument("--batch-size", type=int, default=None, help="позиций в одном запросе (1..1000)")
    p.add_argument("--retries", type=int, default=None, help="сколько ретраев делать перед фиксацией ошибки")
    return p


def to_settings_args(args: argparse.Namespace) -> dict:
    return {
        "warehouse_id": args.warehouse_id,
        "stocks_csv_path": args.csv,
        "sync_interval_seconds": args.interval,
        "web_port": args.port,
        "web_host": args.host,
        "wb_token": args.token,
        "wb_batch_size": args.batch_size,
        "wb_max_retries": args.retries,
        "auto_confirm_reset": True if args.confirm_reset else None,
    }


def prepare_settings(args: argparse.Namespace) -> Settings:
    """CLI-флаги прокидываем в окружение процесса: так настройки остаются единственным механизмом."""
    mapping = {
        "warehouse_id": "WB_WAREHOUSE_ID",
        "stocks_csv_path": "STOCKS_CSV_PATH",
        "sync_interval_seconds": "SYNC_INTERVAL_SECONDS",
        "web_port": "WEB_PORT",
        "web_host": "WEB_HOST",
        "wb_token": "WB_TOKEN",
        "wb_batch_size": "WB_BATCH_SIZE",
        "wb_max_retries": "WB_MAX_RETRIES",
    }
    for attr, env_name in mapping.items():
        value = getattr(args, attr, None)
        if value is not None:
            import os

            os.environ[env_name] = str(value)
    if args.confirm_reset:
        import os

        os.environ["AUTO_CONFIRM_RESET"] = "true"
    return load_settings(env_file=args.env if args.env else None)


def print_report(report) -> None:
    """Человеческое резюме прохода в консоль (режимы --once и --check)."""
    c = report.counters if isinstance(report.counters, dict) else {}
    print("=" * 78)
    print(f"Проход завершён: {report.status}   длительность: {report.duration_ms} мс")
    print(f"  {report.message}")
    print(
        "  склад={wh} режим={mode} строк выгрузки={rows} размеров в WB={cat} карточек={cards}".format(
            wh=c.get("warehouse_id"), mode=report.mode, rows=c.get("csv_rows"),
            cat=c.get("catalog"), cards=c.get("catalog_cards"),
        )
    )
    print(
        "  обновлено={u} без изменений={n} не прошло={f} покрыто выгрузкой={cov} "
        "запросов={rq} ретраев={rt} ответов 429={rl}".format(
            u=c.get("updated"), n=c.get("unchanged", 0) + c.get("absent_zero", 0), f=c.get("failed"),
            cov=c.get("covered"), rq=c.get("requests"), rt=c.get("retries"), rl=c.get("rate_limited"),
        )
    )
    groups: dict[str, int] = {}
    for issue in report.issues or []:
        groups[issue.get("kind", "?")] = groups.get(issue.get("kind", "?"), 0) + 1
    if groups:
        print("  Проблемы данных: " + ", ".join(f"{k}×{v}" for k, v in sorted(groups.items(), key=lambda kv: -kv[1])))
    for err in (report.errors or [])[:10]:
        print(
            "  НЕ ПРОШЛО: chrtId={cid} баркод={sku} остаток={amt} HTTP={st} код={code}: {error}".format(**err)
        )
    if len(report.errors or []) > 10:
        print(f"  … и ещё {len(report.errors) - 10} таких же позиций (полный список — на странице мониторинга)")
    if report.gate:
        print(f"  ОЖИДАНИЕ ПОДТВЕРЖДЕНИЯ: {report.gate.get('message')}")
    print("  Подробный лог всех запросов/ответов: logs/wb_http.jsonl")
    print("=" * 78)


async def run_once(rt: Runtime, full: bool) -> int:
    """Ровно один проход и выход — режим для контрольной «Проверки»."""
    report = await rt.service.run_pass("once", force_full=full)
    print_report(report)
    if report.status in (STATUS_OK, STATUS_PARTIAL):
        return EXIT_OK
    if str(report.status).startswith("awaiting"):
        return EXIT_WAITING
    return EXIT_ERROR


async def run_check(rt: Runtime) -> int:
    """Диагностика без единой записи в WB: токен, склады, карточки, выгрузка, чтение остатков."""
    service = rt.service
    code = EXIT_OK
    print("1) Склады продавца (GET /api/v3/warehouses):")
    try:
        warehouses = await rt.client.get_warehouses()
    except WBError as exc:
        print(f"   ОШИБКА: {exc.short()} — проверьте WB_TOKEN и адреса API")
        return EXIT_ERROR
    for w in warehouses:
        print(f"   id={w.get('id')}  {w.get('name')}  офис={w.get('officeId')}  cargoType={w.get('cargoType')}")
    wh_id, _active, message = await service.resolve_warehouse()
    print(f"2) Выбор склада: {message}")
    if wh_id is None:
        code = EXIT_WAITING
    print("3) Карточки (POST /content/v2/get/cards/list):")
    t0 = time.monotonic()
    try:
        catalog = await service.ensure_catalog(force=True)
        print(
            f"   карточек={catalog.cards} размеров={len(catalog.chrt_to_skus)} "
            f"баркодов={len(catalog.sku_to_chrts)} за {int((time.monotonic() - t0) * 1000)} мс"
        )
    except Exception as exc:  # noqa: BLE001
        print(f"   ОШИБКА: {exc}")
        return EXIT_ERROR
    print("4) Выгрузка stocks.csv:")
    snap = read_csv_file(rt.settings.stocks_csv_path, rt.settings.max_amount)
    print(f"   {json.dumps(snap.counts(), ensure_ascii=False)}")
    if snap.error:
        print(f"   ошибка чтения: {snap.error}")
    for issue in snap.issues[:15]:
        print(f"   {issue.severity}: {issue.kind} {issue.barcode} {issue.message}")
    if wh_id is not None:
        sample = list(catalog.chrt_to_skus)[:500]
        try:
            current = await rt.client.get_stocks(wh_id, sample)
            print(f"5) Остатки на складе {wh_id}: прочитано {len(current)} из {len(sample)} (только чтение)")
            for cid, amt in list(current.items())[:5]:
                print(f"   chrtId={cid} amount={amt} баркод={(catalog.chrt_to_skus.get(cid) or ['—'])[0]}")
        except WBError as exc:
            print(f"5) ОШИБКА чтения остатков: {exc.short()}")
            code = EXIT_ERROR
    print("6) --check ничего не меняет: были только GET складов, POST чтения остатков и POST списка карточек.")
    return code


async def run_headless(rt: Runtime) -> int:
    """Только планировщик, без веб-сервера (--no-web)."""
    import signal

    rt.scheduler.start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, AttributeError, ValueError):  # pragma: no cover
            pass
    rt.logger.info("HEADLESS_RUN веб-сервер не поднят, страница мониторинга недоступна")
    await stop.wait()
    await rt.scheduler.stop()
    await shutdown_runtime(rt)
    return EXIT_OK


async def run_daemon(rt: Runtime) -> int:
    """Штатный режим: веб-мониторинг + планировщик (lifespan сам их запускает и останавливает)."""
    import uvicorn

    app = create_app(rt)
    config = uvicorn.Config(
        app,
        host=rt.settings.web_host,
        port=rt.settings.web_port,
        log_config=None,
        access_log=False,
        lifespan="on",
    )
    await uvicorn.Server(config).serve()
    await shutdown_runtime(rt)
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    # Windows-консоль по умолчанию в cp866/cp1251: русские сообщения в логах превращаются в кракозябры.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, OSError):  # pragma: no cover
            pass
    args = build_parser().parse_args(argv)
    settings = prepare_settings(args)
    problems = settings.validate()
    if problems:
        print("Ошибка конфигурации:")
        for item in problems:
            print("  -", item)
        print("Заполните WB_TOKEN (в файле .env рядом с проектом или в переменных окружения).")
        return EXIT_CONFIG
    rt = create_runtime(settings)
    try:
        if args.check:
            return asyncio.run(run_check(rt))
        if args.once:
            return asyncio.run(run_once(rt, args.full))
        if args.no_web:
            return asyncio.run(run_headless(rt))
        print(f"Сервис остатков WB запущен: http://{settings.web_host}:{settings.web_port}")
        return asyncio.run(run_daemon(rt))
    except KeyboardInterrupt:
        print("\nОстановлено пользователем (Ctrl+C).")
        return EXIT_OK
    finally:
        try:
            asyncio.run(shutdown_runtime(rt))
        except RuntimeError:  # pragma: no cover - петля уже закрыта
            pass


if __name__ == "__main__":
    sys.exit(main())



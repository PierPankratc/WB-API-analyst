"""Точка входа сервиса.

Запуск одной командой (см. README):
    python -m app.main                 # демон: веб-мониторинг + проход раз в минуту
    python -m app.main --once          # ровно один проход и выход (режим «Проверка»)
    python -m app.main --check         # диагностика без изменения данных (токен, склады, карточки)
    python -m app.main --supply        # сборка маркированных заданий в поставку: план, ничего не пишет

Ключевые опции переопределяют .env и переменные окружения:
    --warehouse-id N   выбрать склад FBS явно (иначе: один склад — автоматически,
                       несколько — сервис остановится и будет ждать подтверждения)
    --warehouse-map "Люберцы=780531;Основной=895977"
                       связать имя склада из колонки «склад» выгрузки со складом WB
    --marked-codes TS-0011,TS-0368   артикулы, ставшие маркированными (Честный знак)
    --marking-codes PATH             файл кодов маркировки, выгруженный из Честного знака
    --create-supply    разрешить реально создать поставку в WB (по умолчанию только план)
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
from .marking import load_codes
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
    p.add_argument("--warehouse-map", default=None, help="привязка склада выгрузки к складу WB: «Люберцы=780531;Основной=895977»")
    p.add_argument("--csv", default=None, help="путь к stocks.csv")
    p.add_argument("--supply", action="store_true", help="собрать задания по маркированным товарам в поставку и показать план")
    p.add_argument("--create-supply", action="store_true", help="разрешить реально создать поставку в WB (по умолчанию только план)")
    p.add_argument("--marked-codes", default=None, help="артикулы маркированных товаров через запятую: TS-0011,TS-0368")
    p.add_argument("--marking-codes", default=None, help="путь к файлу кодов маркировки Честного знака")
    p.add_argument("--interval", type=float, default=None, help="период прохода, секунд")
    p.add_argument("--port", type=int, default=None, help="порт веб-мониторинга")
    p.add_argument("--host", default=None, help="хост веб-мониторинга")
    p.add_argument("--token", default=None, help="токен продавца WB")
    p.add_argument("--env", default=None, help="путь к файлу .env")
    p.add_argument("--batch-size", type=int, default=None, help="позиций в одном запросе (1..1000)")
    p.add_argument("--retries", type=int, default=None, help="сколько ретраев делать перед фиксацией ошибки")
    return p


def prepare_settings(args: argparse.Namespace) -> Settings:
    """Переводит флаги командной строки в настройки без побочных эффектов для окружения.

    Имена ключей берутся из app.config.CLI_KEYS — того же словаря, который читает
    load_settings, поэтому CLI-флаг не может «потеряться» из-за рассинхрона имён.
    """
    cli = {
        "token": args.token,
        "warehouse_id": args.warehouse_id,
        "warehouse_map": args.warehouse_map,
        "csv": args.csv,
        "interval": args.interval,
        "port": args.port,
        "host": args.host,
        "batch_size": args.batch_size,
        "retries": args.retries,
        "marked_codes": args.marked_codes,
        "marking_codes": args.marking_codes,
        "create_supply": True if args.create_supply else None,
        "confirm_reset": True if args.confirm_reset else None,
    }
    return load_settings(cli=cli, env_file=args.env if args.env else None)


def print_report(report) -> None:
    """Человеческое резюме прохода в консоль (режимы --once и --check)."""
    c = report.counters if isinstance(report.counters, dict) else {}
    print("=" * 78)
    print(f"Проход завершён: {report.status}   длительность: {report.duration_ms} мс")
    print(f"  {report.message}")
    print(
        "  склад(ы)={wh} режим={mode} строк выгрузки={rows} позиций={pos} размеров в WB={cat} карточек={cards}".format(
            wh=c.get("warehouse_id") or [w.get("warehouse_id") for w in c.get("warehouses") or []],
            mode=report.mode, rows=c.get("csv_rows"), pos=c.get("csv_positions"),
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
    for key, wc in (c.get("by_warehouse") or {}).items():
        print(
            "  склад {key}: {name} (выгрузка «{exp}», режим {mode}) — обновлено {updated}, без изменений "
            "{unch}, не прошло {failed}, прочитано остатков {read}".format(
                key=key, name=wc.get("warehouse_name"), exp=wc.get("export_warehouse") or "(колонки нет)",
                mode=wc.get("mode"), updated=wc.get("updated"),
                unch=(wc.get("unchanged", 0) + wc.get("absent_zero", 0)),
                failed=wc.get("failed"), read=wc.get("stocks_read"),
            )
        )
    marking = c.get("marking") or {}
    if marking:
        print(
            "  маркировка: заданий в поставку {a} ({u} ед., {k} кодов), в листе ожидания {w} ({wu} ед., "
            "не хватает {miss} кодов), неиспользованных кодов {un}; поставка: {sid}{dry}".format(
                a=marking.get("assignments"), u=marking.get("units"), k=marking.get("codes_reserved"),
                w=marking.get("waiting"), wu=marking.get("waiting_units"), miss=marking.get("codes_missing"),
                un=marking.get("unused_codes"), sid=marking.get("supply_id") or "не создавалась",
                dry=" (план, dry-run)" if marking.get("dry_run") else "",
            )
        )
    groups: dict[str, int] = {}
    for issue in report.issues or []:
        groups[issue.get("kind", "?")] = groups.get(issue.get("kind", "?"), 0) + 1
    if groups:
        print("  Проблемы данных: " + ", ".join(f"{k}×{v}" for k, v in sorted(groups.items(), key=lambda kv: -kv[1])))
    for err in (report.errors or [])[:10]:
        print(
            "  НЕ ПРОШЛО: склад={wh} chrtId={cid} баркод={sku} остаток={amt} HTTP={st} код={code}: {error}".format(
                wh=err.get("warehouse_id") or "-", **err
            )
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
    """Диагностика без единой записи в WB: токен, склады, выгрузка, карточки, остатки, маркировка."""
    service = rt.service
    settings = rt.settings
    code = EXIT_OK
    print("1) Склады продавца (GET /api/v3/warehouses):")
    try:
        warehouses = await rt.client.get_warehouses()
    except WBError as exc:
        print(f"   ОШИБКА: {exc.short()} — проверьте WB_TOKEN и адреса API")
        return EXIT_ERROR
    for w in warehouses:
        print(f"   id={w.get('id')}  {w.get('name')}  офис={w.get('officeId')}  cargoType={w.get('cargoType')}")

    print("2) Выгрузка stocks.csv:")
    snap = read_csv_file(settings.stocks_csv_path, settings.max_amount)
    print(f"   {json.dumps(snap.counts(), ensure_ascii=False)}")
    if snap.error:
        print(f"   ошибка чтения: {snap.error}")
    for issue in snap.issues[:15]:
        print(f"   {issue.severity}: {issue.kind} склад={issue.warehouse or '-'} {issue.barcode} {issue.message}")

    print("3) Сопоставление складов прохода:")
    targets, _active, unresolved, message = await service.resolve_warehouses(snap)
    print(f"   {message}")
    for t in targets:
        print(
            f"   цель: id={t.warehouse_id} «{t.warehouse_name}» <- выгрузка «{t.export_name or '(колонки нет)'}» ({t.by})"
        )
    if not targets or unresolved:
        code = EXIT_WAITING

    print("4) Карточки (POST /content/v2/get/cards/list):")
    t0 = time.monotonic()
    try:
        catalog = await service.ensure_catalog(force=True)
        print(
            f"   карточек={catalog.cards} размеров={len(catalog.chrt_to_skus)} "
            f"баркодов={len(catalog.sku_to_chrts)} маркированных размеров={len(catalog.marked_chrts)} "
            f"за {int((time.monotonic() - t0) * 1000)} мс"
        )
    except Exception as exc:  # noqa: BLE001
        print(f"   ОШИБКА: {exc}")
        return EXIT_ERROR
    if settings.marked_set:
        marked = [
            (cid, catalog.chrt_to_vendor.get(cid), catalog.chrt_to_nm.get(cid))
            for cid, vendor in catalog.chrt_to_vendor.items()
            if settings.is_marked(vendor)
        ]
        print(f"   маркированные артикулы из настройки: {settings.marked_vendor_codes}")
        print(f"   таких размеров в каталоге: {len(marked)}")
        for row in marked[:12]:
            print(f"   chrtId={row[0]} артикул={row[1]} nmId={row[2]}")
    ledger = load_codes(settings.marking_codes_path)
    print(f"5) Коды маркировки ({settings.marking_codes_path}):")
    print(f"   {json.dumps(ledger.counts(), ensure_ascii=False)}")
    for issue in ledger.issues[:10]:
        print(f"   {issue.severity}: {issue.kind} строка={issue.line_no} баркод={issue.barcode}: {issue.message}")

    sample = list(catalog.chrt_to_skus)[:500]
    for t in targets:
        try:
            current = await rt.client.get_stocks(t.warehouse_id, sample)
            print(
                f"6) Остатки на складе {t.warehouse_id} «{t.warehouse_name}»: прочитано {len(current)} "
                f"из {len(sample)} (только чтение)"
            )
            for cid, amt in list(current.items())[:5]:
                print(f"   chrtId={cid} amount={amt} баркод={(catalog.chrt_to_skus.get(cid) or ['—'])[0]}")
        except WBError as exc:
            print(f"6) ОШИБКА чтения остатков склада {t.warehouse_id}: {exc.short()}")
            code = EXIT_ERROR

    routes = await rt.client.probe_supply_routes()
    print(
        "7) Доступность методов поставок (только GET/OPTIONS): "
        + json.dumps({k: v for k, v in routes.items() if k != "probes"}, ensure_ascii=False)
    )
    if not routes.get("can_set_codes"):
        print(
            "   Контур не умеет передавать коды маркировки: поставку создавать нельзя, доступен "
            "только план (--supply без --create-supply)."
        )
    print("8) --check ничего не меняет: только чтения складов, выгрузки, карточек, остатков и зонд маршрутов.")
    return code


async def run_supply(rt: Runtime, create: bool) -> int:
    """Сборка заданий по маркированным товарам в поставку (Честный знак): план или запись."""
    plan = await rt.service.build_supply(create=create)
    print("=" * 78)
    if plan.get("error"):
        print(f"Поставка не собрана: {plan['error']}")
        return EXIT_ERROR
    c = plan.get("counters") or {}
    print(f"Поставка: {'СОЗДАНА id=' + plan['supply_id'] if plan.get('supply_id') else 'НЕ создавалась (только план)'}")
    print(f"  маркированные артикулы: {plan.get('marked_vendor_codes')}")
    print(f"  файл кодов: {plan.get('codes_path')}")
    print(f"  реестр кодов: {json.dumps(plan.get('ledger'), ensure_ascii=False)}")
    print(
        "  в поставку: {a} заданий на {u} единиц (кодов закреплено {k}); лист ожидания: {w} заданий "
        "на {wu} единиц (не хватает {miss} кодов); кодов без заданий: {un}".format(
            a=c.get("assignments"), u=c.get("units"), k=c.get("codes_reserved"), w=c.get("waiting"),
            wu=c.get("waiting_units"), miss=c.get("codes_missing"), un=c.get("unused_codes"),
        )
    )
    print("  склады: " + json.dumps(c.get("warehouses"), ensure_ascii=False))
    if plan.get("assignments"):
        print("  ЕДЕТ В ПОСТАВКУ:")
        for a in plan["assignments"]:
            print(
                "   склад {wid} «{exp}» chrtId={cid} артикул={vc} баркод={bc} единиц={q} кодов={kc}".format(
                    wid=a["warehouse_id"], exp=a["export_warehouse"], cid=a["chrt_id"],
                    vc=a["vendor_code"], bc=a["barcode"], q=a["qty"], kc=a["codes_count"],
                )
            )
    if plan.get("waiting"):
        print("  ЛИСТ ОЖИДАНИЯ (кодов на все единицы не хватает):")
        for w in plan["waiting"]:
            print(
                "   [{kind}] склад {wid} chrtId={cid} артикул={vc} баркод={bc} единиц={q}: {reason}".format(
                    kind=w["kind"], wid=w["warehouse_id"], cid=w["chrt_id"], vc=w["vendor_code"],
                    bc=w["barcode"], q=w["qty"], reason=w["reason"],
                )
            )
    if plan.get("unused_codes"):
        print("  КОДЫ БЕЗ ЗАДАНИЙ:")
        for code in plan["unused_codes"]:
            print(f"   строка {code['line_no']} баркод={code['barcode']}: {code['raw'][:32]}…")
        for issue in plan.get("issues") or []:
            if issue["kind"] == "MARKING_CODE_UNUSED":
                print(f"   причина: {issue['message']}")
    print("  Полный обмен с WB и детали листа ожидания — в logs/wb_http.jsonl и на странице мониторинга.")
    print("=" * 78)
    return EXIT_OK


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
        if args.supply:
            return asyncio.run(run_supply(rt, create=args.create_supply))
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



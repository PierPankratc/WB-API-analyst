"""HTML-страница мониторинга (требование 8 ТЗ).

Показывает: когда был последний проход, сколько товаров обновлено и что не прошло.
Никаких внешних ассетов и JS-фреймворков: самодостаточная страница с автообновлением.
"""
from __future__ import annotations

import html
import json

STATUS_LABELS = {
    "ok": ("Всё прошло", "good"),
    "ok_with_errors": ("Прошло с ошибками", "warn"),
    "error": ("Ошибка прохода", "bad"),
    "running": ("Идёт проход", "info"),
    "awaiting_warehouse_confirmation": ("Ждёт выбора склада", "hold"),
    "awaiting_reset_confirmation": ("Ждёт подтверждения обнуления", "hold"),
}

ISSUE_LABELS = {
    "SKU_NOT_IN_CATALOG": "баркода нет в карточках WB",
    "NOT_IN_EXPORT": "размер не попал в выгрузку → отправлен 0",
    "CHRT_CONFLICT": "у размера несколько баркодов с разными остатками → 0",
    "DUPLICATE_CONFLICT": "дубль баркода с разным остатком → 0",
    "DUPLICATE_SAME": "полный дубль строки, схлопнут",
    "INVALID_VALUE": "не число в остатке → 0",
    "EMPTY_VALUE": "пустой остаток → 0",
    "NEGATIVE": "отрицательный остаток → 0",
    "FRACTION_FLOORED": "дробный остаток → округление вниз",
    "CLAMPED": "остаток больше максимума WB → ограничен",
    "MISSING_COLUMN": "в строке нет столбца остатка",
    "EMPTY_BARCODE": "пустой баркод",
    "SUSPICIOUS_BARCODE": "баркод с нецифрами",
    "EXTRA_COLUMNS": "лишние столбцы в строке",
    "EMPTY_LINE": "пустая строка",
    "HEADER_SKIPPED": "служебное",
    "RESET_ALL": "выгрузки нет → обнуляем весь склад",
    "WAREHOUSE_GATE": "нужно выбрать склад",
    "CSV_LOCKED": "файл выгрузки не читается → проход пропущен, остатки не менялись",
    "CSV_REREAD_OK": "первое чтение файла сорвалось (перезапись), второе удалось",
    "SHRINK_DETECTED": "выгрузка резко усохла → непокрытые размеры отправлены в 0",
    "REQUEST_BUDGET_EXCEEDED": "исчерпан бюджет запросов на проход → повтор в следующем проходе",
    "STOCKS_READ_FAILED": "не удалось прочитать остатки WB",
    "CATALOG_FROM_CACHE": "карточки из кэша",
    "DECODE_REPLACED": "проблемы декодирования файла",
}

CSS = """
:root{color-scheme:light dark}
body{font:14px/1.45 -apple-system,Segoe UI,Roboto,Arial,sans-serif;margin:0;padding:24px;background:#f5f6f8;color:#18202a}
@media (prefers-color-scheme:dark){body{background:#14181e;color:#e6ebf1}.card,.pill,table{background:#1c222b;border-color:#2a323e}th{background:#222a35}}
h1{font-size:20px;margin:0 0 4px}h2{font-size:15px;margin:0 0 10px;text-transform:uppercase;letter-spacing:.04em;opacity:.75}
.wrap{max-width:1180px;margin:0 auto}
.card{background:#fff;border:1px solid #dde2e9;border-radius:10px;padding:16px;margin-bottom:16px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px}
.kpi{border:1px solid #dde2e9;border-radius:8px;padding:10px 12px;background:#fbfcfd}
@media (prefers-color-scheme:dark){.kpi{background:#212832;border-color:#2a323e}}
.kpi b{display:block;font-size:22px;line-height:1.1}.kpi span{font-size:12px;opacity:.7}
.pill{display:inline-block;padding:3px 9px;border-radius:999px;font-size:12px;border:1px solid transparent}
.good{background:#e2f5e6;color:#17691f;border-color:#bfe6c5}
.warn{background:#fdf3d7;color:#8a5c00;border-color:#f2e0ad}
.bad{background:#fbe3e3;color:#96201d;border-color:#f3c4c4}
.info{background:#e3eefb;color:#1c4f8a;border-color:#c3daf3}
.hold{background:#efe6fb;color:#5b2a9c;border-color:#dcccf3}
table{width:100%;border-collapse:collapse;background:#fff;font-size:13px}
th,td{padding:6px 8px;border:1px solid #dde2e9;text-align:left;vertical-align:top}
th{background:#f0f2f5;font-weight:600}
td.num{text-align:right;font-variant-numeric:tabular-nums}
code,.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12px}
.banner{border-left:5px solid #8a5c00}
.banner form{display:inline-block;margin:6px 8px 0 0}
input[type=number]{width:120px;padding:5px;border:1px solid #ccd;border-radius:6px;background:#fff;color:inherit}
button{padding:6px 12px;border-radius:6px;border:1px solid #99a;background:#2f6feb;color:#fff;cursor:pointer;font-size:13px}
button.secondary{background:transparent;color:inherit;border-color:#99a}
details{margin-top:8px}summary{cursor:pointer;opacity:.8}
pre{white-space:pre-wrap;word-break:break-word;background:#0f141a;color:#d7e0ea;padding:10px;border-radius:8px;max-height:420px;overflow:auto}
.muted{opacity:.65;font-size:12px}
.row{display:flex;gap:16px;flex-wrap:wrap;align-items:center}
"""


def esc(value) -> str:
    if value is None:
        return ""
    return html.escape(str(value))


def badge(status: str) -> str:
    text, css = STATUS_LABELS.get(status, (status, "info"))
    return f'<span class="pill {css}">{esc(text)}</span>'


def ms(value) -> str:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "—"
    if v < 1000:
        return f"{v:.0f} мс"
    return f"{v / 1000:.1f} с"


def kpi(label: str, value, note: str = "") -> str:
    return f'<div class="kpi"><b>{esc(value if value not in (None, "") else "—")}</b><span>{esc(label)}</span>' f'{f"<div class=muted>{esc(note)}</div>" if note else ""}</div>'


def pretty(value) -> str:
    return esc(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def _gate(snap: dict) -> str:
    """Баннер «сервис остановился и ждёт подтверждения» — с кнопками выбора склада/обнуления."""
    gate = snap.get("gate") or {}
    if not gate:
        return ""
    if gate.get("type") == "awaiting_warehouse_confirmation":
        buttons = "".join(
            '<form method="post" action="/actions/warehouse">'
            '<button type="submit" name="warehouse_id" value="{wid}">'
            "Подтвердить «{name}» (id={wid}, офис {office})</button></form>".format(
                wid=esc(w.get("id")), name=esc(w.get("name")), office=esc(w.get("office_id"))
            )
            for w in gate.get("warehouses") or []
        )
        hint = "Можно и без страницы: задайте WB_WAREHOUSE_ID в .env и перезапустите, либо запустите с --warehouse-id N."
        return (
            '<div class="card banner"><h2>Нужно подтверждение: на аккаунте несколько складов</h2>'
            "<p>{msg}</p>{btn}<p class=\"muted\">{hint}</p></div>".format(
                msg=esc(gate.get("message")), btn=buttons, hint=hint
            )
        )
    hint = (
        "Можно и без страницы: python -m app.main --once --confirm-reset "
        "или AUTO_CONFIRM_RESET=true в .env (тогда обнуление выполняется без остановки)."
    )
    return (
        '<div class="card banner"><h2>Нужно подтверждение: выгрузка недоступна или резко усохла</h2>'
        "<p>{msg}</p>"
        '<form method="post" action="/actions/confirm-reset">'
        '<button type="submit">Подтвердить обнуление склада</button></form>'
        '<p class="muted">{hint}</p></div>'.format(msg=esc(gate.get("message")), hint=hint)
    )


def _summary(snap: dict) -> str:
    """Главная панель: когда последний проход, сколько обновлено и что не прошло."""
    rep = snap.get("last_report") or {}
    run = snap.get("latest_run") or {}
    c = rep.get("counters") or {}
    stats = snap.get("store_stats") or {}
    status = rep.get("status") or run.get("status") or "прохода ещё не было"
    finished = rep.get("finished_at") or run.get("finished_at") or "—"
    duration = rep.get("duration_ms") or run.get("duration_ms")
    cards = "".join(
        [
            kpi("Последний проход", finished, f"старт: {rep.get('started_at') or '—'}"),
            kpi("Длительность", ms(duration), f"режим: {rep.get('mode') or '—'}"),
            kpi("Обновлено", c.get("updated", run.get("updated")), "позиций принято WB"),
            kpi("Без изменений", c.get("unchanged", run.get("unchanged")), "остаток WB уже совпадал"),
            kpi("Не прошло", c.get("failed", run.get("failed")), "уходит в повторную очередь"),
            kpi("В очереди повторов", stats.get("pending"), "ждут своего прохода"),
            kpi("Размеров в WB", c.get("catalog", stats.get("catalog_count")), f"карточек: {c.get('catalog_cards', '—')}"),
            kpi("Строк в выгрузке", c.get("csv_rows"), f"уникальных баркодов: {c.get('csv_items', '—')}"),
            kpi("Запросов WB за проход", c.get("requests", "—"), f"ретраев: {c.get('retries', '—')}"),
            kpi("Склад", c.get("warehouse_id") or (snap.get("warehouse_confirmed") or {}).get("id") or "—",
                (snap.get("warehouse_confirmed") or {}).get("name") or "не выбран"),
        ]
    )
    running = "" if status == "running" else ('<span class="pill info">идёт проход</span>' if snap.get("running") else "")
    return (
        '<div class="card"><div class="row"><h2>Сводка</h2>{badge}{running}'
        '<span class="muted">следующий проход: {next}</span>'
        '<form method="post" action="/actions/run"><button type="submit">Прогнать сейчас</button></form>'
        '<form method="post" action="/actions/run-full">'
        '<button type="submit" class="secondary">Прогнать полный сверочный проход</button></form></div>'
        '<div class="grid">{cards}</div></div>'
    ).format(badge=badge(status), running=running, next=esc(snap.get("next_run_at") or "—"), cards=cards)


def _issues(snap: dict) -> str:
    """Проблемы данных выгрузки, сгруппированные по типу."""
    rep = snap.get("last_report") or {}
    issues = rep.get("issues") or []
    if not issues:
        return (
            '<div class="card"><h2>Проблемы данных в выгрузке</h2>'
            '<p class="muted">В последнем проходе проблем не найдено.</p></div>'
        )
    groups: dict[str, list] = {}
    for item in issues:
        groups.setdefault(item.get("kind") or "?", []).append(item)
    rows = ""
    for kind, items in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        sev = items[0].get("severity") or "info"
        samples = []
        for it in items[:3]:
            bit = " ".join(x for x in [f"стр. {it.get('line_no')}" if it.get("line_no") else "", it.get("barcode") or "", (f"значение {it.get('raw')!r}" if it.get("raw") else "")] if x)
            samples.append(bit or it.get("message", "")[:60])
        rows += (
            '<tr><td><span class="pill {sev}">{sevtext}</span></td>'
            '<td class="mono">{kind}</td><td>{label}</td><td class="num">{n}</td>'
            '<td class="muted">{samples}</td></tr>'
        ).format(
            sev=sev,
            sevtext={"error": "ошибка", "warning": "предупреждение"}.get(sev, "инфо"),
            kind=esc(kind),
            label=esc(ISSUE_LABELS.get(kind, items[0].get("message", "")[:80])),
            n=len(items),
            samples=esc(" · ".join(samples)),
        )
    return (
        '<div class="card"><h2>Проблемы данных в выгрузке ({total})</h2>'
        "<table><tr><th>уровень</th><th>тип</th><th>что это значит</th><th>сколько</th><th>примеры</th></tr>"
        "{rows}</table>"
        '<p class="muted">Некорректные значения отправляются на WB как 0, дробные — округлением вниз. '
        "Каждая такая строка остаётся видимой здесь и в логе.</p></div>"
    ).format(total=len(issues), rows=rows)


def _failures(snap: dict) -> str:
    """Блок «что не прошло»: отказы WB по каждой позиции + очередь повторов."""
    rep = snap.get("last_report") or {}
    errors = rep.get("errors") or []
    pending = snap.get("pending") or []
    if not errors and not pending:
        return (
            '<div class="card"><h2>Что не прошло</h2>'
            '<p><span class="pill good">ни одной непроведённой позиции</span></p>'
            '<p class="muted">WB принял все отправленные остатки. Постоянные ошибки данных '
            "(баркода нет в карточках WB и тому подобное) видны в блоке проблем данных ниже.</p></div>"
        )
    rows = ""
    for err in errors[:100]:
        detail = (" · " + (err.get("detail") or "")[:180]) if err.get("detail") else ""
        rows += (
            "<tr><td class=num>{cid}</td><td class=mono>{sku}</td><td class=num>{amt}</td>"
            "<td class=num>{status}</td><td class=mono>{code}</td><td>{error}</td>"
            "<td class=num>{attempts}</td><td class=num>{req}</td></tr>"
        ).format(
            cid=esc(err.get("chrt_id")), sku=esc(err.get("sku")), amt=esc(err.get("amount")),
            status=esc(err.get("status")), code=esc(err.get("code")),
            error=esc(str(err.get("error") or "") + detail),
            attempts=esc(err.get("attempts")), req=esc((err.get("request_id") or "")[:12]),
        )
    pend = ""
    for row in pending[:100]:
        pend += (
            "<tr><td class=num>{cid}</td><td class=mono>{sku}</td><td class=num>{amt}</td>"
            "<td class=num>{attempts}</td><td>{error}</td><td class=num>{status}</td><td>{updated}</td></tr>"
        ).format(
            cid=esc(row.get("chrt_id")), sku=esc(row.get("sku")), amt=esc(row.get("amount")),
            attempts=esc(row.get("attempts")), error=esc(row.get("last_error")),
            status=esc(row.get("last_status")), updated=esc(row.get("updated_at")),
        )
    errors_table = (
        "<table><tr><th>chrtId</th><th>баркод</th><th>остаток</th><th>HTTP</th><th>код</th>"
        "<th>что сказал WB</th><th>попыток</th><th>requestId</th></tr>{rows}</table>".format(rows=rows)
        if rows
        else ""
    )
    pending_table = (
        "<h2 style=\"margin-top:14px\">Очередь повторов</h2>"
        "<table><tr><th>chrtId</th><th>баркод</th><th>остаток</th><th>повторов</th>"
        "<th>последняя ошибка</th><th>HTTP</th><th>обновлено</th></tr>{rows}</table>".format(rows=pend)
        if pend
        else ""
    )
    return (
        '<div class="card"><h2>Что не прошло ({n} в этом проходе, {p} всего в очереди повторов)</h2>'
        "{errors}{pending}"
        '<p class="muted">Каждая такая позиция повторяется в следующих проходах, пока WB её не примет; '
        "внутри прохода делается первая попытка плюс указанное в настройках число ретраев, после чего "
        "ошибка фиксируется в логе и в этой таблице.</p></div>"
    ).format(n=len(errors), p=len(pending), errors=errors_table, pending=pending_table)


def _history(snap: dict) -> str:
    """История проходов из SQLite."""
    stats = snap.get("store_stats") or {}
    rows = ""
    for run in (snap.get("runs") or [])[:15]:
        rows += (
            "<tr><td class=num>{id}</td><td>{started}</td><td>{finished}</td><td class=num>{dur}</td>"
            "<td>{mode}</td><td>{trig}</td><td>{status}</td><td class=num>{upd}</td><td class=num>{unch}</td>"
            "<td class=num>{failed}</td><td class=num>{planned}</td><td class=mono>{sha}</td></tr>"
        ).format(
            id=esc(run.get("id")), started=esc(run.get("started_at")), finished=esc(run.get("finished_at")),
            dur=ms(run.get("duration_ms")), mode=esc(run.get("mode")), trig=esc(run.get("trigger")),
            status=badge(run.get("status")), upd=esc(run.get("updated")), unch=esc(run.get("unchanged")),
            failed=esc(run.get("failed")), planned=esc(run.get("planned")), sha=esc((run.get("file_sha") or "")[:10]),
        )
    table = (
        "<table><tr><th>#</th><th>старт</th><th>финиш</th><th>длительность</th><th>режим</th><th>кто запустил</th>"
        "<th>итог</th><th>обновлено</th><th>без изменений</th><th>не прошло</th><th>отправлено</th>"
        "<th>хэш выгрузки</th></tr>{rows}</table>".format(rows=rows)
        if rows
        else '<p class="muted">Истории проходов ещё нет.</p>'
    )
    runs_stats = stats.get("runs") or {}
    return (
        '<div class="card"><h2>История проходов</h2>{table}'
        '<p class="muted">Всего проходов: {total} (успешных {ok}, с ошибками {err}, остановленных на '
        "подтверждении {wait}). База состояния: <code>{db}</code>.</p></div>"
    ).format(
        table=table,
        total=runs_stats.get("total", 0),
        ok=runs_stats.get("ok", 0),
        err=runs_stats.get("errored", 0),
        wait=runs_stats.get("waiting", 0),
        db=esc(stats.get("db_path", "")),
    )


def _details(snap: dict) -> str:
    """Настройки, метрики клиента и сырой отчёт последнего прохода (пригодится на созвоне)."""
    settings = snap.get("settings") or {}
    client = snap.get("client") or {}
    cfg = "".join(
        "<tr><td>{k}</td><td class=mono>{v}</td></tr>".format(k=esc(k), v=esc(v))
        for k, v in settings.items()
    )
    limits = "".join(
        "<tr><td>{host}</td><td class=num>{rps}</td><td class=num>{tokens}</td><td>{paused}</td></tr>".format(
            host=esc(host), rps=esc(val.get("rps")), tokens=esc(val.get("tokens")),
            paused=("да" if val.get("paused") else "нет"),
        )
        for host, val in (client.get("limits") or {}).items()
    )
    misc = "".join(
        "<tr><td>{k}</td><td class=num>{v}</td></tr>".format(k=esc(k), v=esc(v))
        for k, v in {
            "запросов всего": client.get("requests"),
            "ретраев всего": client.get("retries"),
            "ответов 429": client.get("rate_limited"),
            "ошибок всего": client.get("errors"),
            "время ожидания лимитов, мс": round(client.get("wait_ms", 0)),
            "карточек в кэше": (snap.get("store_stats") or {}).get("catalog_count"),
            "каталог обновлён": (snap.get("store_stats") or {}).get("catalog_fetched_at"),
            "снимок остатков, позиций": (snap.get("store_stats") or {}).get("snapshot_count"),
            "подтверждённый склад": (snap.get("warehouse_confirmed") or {}).get("id"),
            "подтверждение обнуления": (snap.get("reset_confirmed") or {}).get("signature"),
        }.items()
    )
    raw = pretty({k: snap.get(k) for k in ("gate", "warehouse_confirmed", "reset_confirmed", "last_report")})
    return (
        '<div class="card"><h2>Настройки, метрики и сырой отчёт</h2>'
        "<div class=row><table><tr><th>метрика</th><th>значение</th></tr>{misc}</table>"
        "<table><tr><th>хост</th><th>rps</th><th>токенов</th><th>на паузе</th></tr>{lim}</table></div>"
        "<details><summary>Все настройки</summary><table>{cfg}</table></details>"
        "<details><summary>Сырой отчёт последнего прохода (JSON)</summary><pre>{raw}</pre></details>"
        '<p class="muted">Полные тела всех запросов и ответов WB: <code>logs/wb_http.jsonl</code> '
        "(Authorization маскируется). Человекочитаемый лог: <code>logs/service.log</code>.</p></div>"
    ).format(misc=misc, lim=limits, cfg=cfg, raw=raw)


def render_dashboard(snap: dict) -> str:
    """Собирает страницу мониторинга целиком (требование 8 ТЗ)."""
    settings = snap.get("settings") or {}
    head = (
        "<!doctype html><html lang=ru><head><meta charset=utf-8>"
        "<meta http-equiv=refresh content=5>"
        "<meta name=viewport content=\"width=device-width,initial-scale=1\">"
        f"<title>Остатки WB · мониторинг</title><style>{CSS}</style></head><body><div class=wrap>"
    )
    title = (
        "<div class=card><h1>Сервис остатков Wildberries (FBS, свой склад)</h1>"
        "<p class=muted>Автообновление каждые 5 секунд · выгрузка <code>{csv}</code> · "
        "интервал {interval} с · батч {batch} позиций · ретраев {retries} · токен {token}<br>"
        "API: {mp} (остатки) · {ct} (карточки) · {cm} (общие методы)</p></div>"
    ).format(
        csv=esc(settings.get("stocks_csv_path")),
        interval=esc(settings.get("sync_interval")),
        batch=esc(settings.get("batch_size")),
        retries=esc(settings.get("max_retries")),
        token=esc(settings.get("token")),
        mp=esc(settings.get("marketplace_api_url")),
        ct=esc(settings.get("content_api_url")),
        cm=esc(settings.get("common_api_url")),
    )
    body = "".join([title, _gate(snap), _summary(snap), _failures(snap), _issues(snap), _history(snap), _details(snap)])
    return body + "</div></body></html>"




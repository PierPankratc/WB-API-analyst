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
    "WAREHOUSE_EMPTY": "в строке нет названия склада → её некуда отнести",
    "WAREHOUSE_UNKNOWN": "имя склада из выгрузки не сопоставлено со складом WB",
    "WAREHOUSE_COLUMN": "колонка «склад» найдена, остатки разложены по складам",
    "MARKING_NO_CODES": "маркированное задание без кодов Честного знака → в поставку не идёт",
    "MARKING_SHORTAGE": "кодов маркировки меньше, чем единиц в задании → в поставку не идёт",
    "MARKING_CODE_INVALID": "код маркировки не разбирается (GS1)",
    "MARKING_CODE_SUSPECT": "код маркировки принят, но выгрузку ЧЗ стоит проверить",
    "MARKING_CODE_DUPLICATE": "дубликат кода маркировки: закрепить дважды нельзя",
    "MARKING_CODE_UNUSED": "код маркировки без задания → остаётся в Честном знаке",
    "MARKING_ZERO_QTY": "остаток 0: задание не формируется",
    "MARKING_SUPPLY_PLANNED": "задание включено в план поставки",
    "MARKING_NOT_REQUIRED": "маркированных товаров нет: собирать нечего",
    "MARKING_SUPPLY_NOT_CREATED": "поставка не создавалась (нет полного покрытия кодами или контур не умеет)",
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
    """Баннер «сервис остановился и ждёт подтверждения» — с кнопками выбора/привязки склада и обнуления."""
    gate = snap.get("gate") or {}
    if not gate:
        return ""
    if gate.get("type") == "awaiting_warehouse_confirmation":
        warehouses = gate.get("warehouses") or []
        buttons = "".join(
            '<form method="post" action="/actions/warehouse">'
            '<button type="submit" name="warehouse_id" value="{wid}">'
            "Подтвердить «{name}» (id={wid}, офис {office})</button></form>".format(
                wid=esc(w.get("id")), name=esc(w.get("name")), office=esc(w.get("office_id"))
            )
            for w in warehouses
        )
        # Колонка «склад» в выгрузке могла назвать склад так, что сопоставление по имени не
        # сработало: даём оператору связать имя со складом WB прямо отсюда, одним кликом.
        unresolved = gate.get("unresolved") or []
        links = ""
        if unresolved:
            rows = ""
            for name in unresolved:
                options = "".join(
                    '<option value="{wid}">{name} (id={wid})</option>'.format(
                        wid=esc(w.get("id")), name=esc(w.get("name"))
                    )
                    for w in warehouses
                )
                rows += (
                    "<tr><td class=mono>{name}</td><td><select name=\"warehouse_id\">{opts}</select>"
                    '<input type="hidden" name="export_name" value="{raw}">'
                    '<button type="submit">Привязать и прогнать</button></td></tr>'
                ).format(
                    name=esc(name or "(пустое название)"),
                    raw=esc(name),
                    opts=options,
                )
            links = (
                "<h2 style=\"margin-top:12px\">Имена складов из выгрузки не сопоставлены</h2>"
                "<table><tr><th>имя в выгрузке (колонка «склад»)</th><th>склад WB</th></tr>"
                "{rows}</table><p class=muted>Каждая строка — форма <code>/actions/warehouse-link</code>. "
                "То же самое настройкой: <code>WAREHOUSE_MAP=Люберцы=780531</code> в .env.</p>"
            ).format(rows="".join(f'<form method="post" action="/actions/warehouse-link">{r}</form>' for r in rows))
        hint = (
            "Можно и без страницы: задайте WB_WAREHOUSE_ID или WAREHOUSE_MAP в .env и перезапустите, "
            "либо запустите с --warehouse-id N / --warehouse-map \"Люберцы=780531\"."
        )
        return (
            '<div class="card banner"><h2>Нужно подтверждение: склады выгрузки не сопоставлены с WB</h2>'
            "<p>{msg}</p>{btn}{links}<p class=\"muted\">{hint}</p></div>".format(
                msg=esc(gate.get("message")), btn=buttons, links=links, hint=hint
            )
        )
    hint = (
        "Можно и без страницы: python -m app.main --once --confirm-reset "
        "или AUTO_CONFIRM_RESET=true в .env (тогда обнуление выполняется без остановки)."
    )
    where = gate.get("warehouse_name") or ""
    return (
        '<div class="card banner"><h2>Нужно подтверждение: выгрузка недоступна или резко усохла{where}</h2>'
        "<p>{msg}</p>"
        '<form method="post" action="/actions/confirm-reset">'
        '<button type="submit">Подтвердить обнуление склада</button></form>'
        '<p class="muted">{hint}</p></div>'.format(
            where=(" — " + esc(where)) if where else "", msg=esc(gate.get("message")), hint=hint
        )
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
    by_wh = c.get("by_warehouse") or {}
    wh_names = ", ".join(
        f"{(w.get('warehouse_name') or '?')}[{w.get('export_warehouse') or '—'}]" for w in by_wh.values()
    ) or ((snap.get("warehouse_confirmed") or {}).get("name") or "не выбран")
    cards = "".join(
        [
            kpi("Последний проход", finished, f"старт: {rep.get('started_at') or '—'}"),
            kpi("Длительность", ms(duration), f"режим: {rep.get('mode') or '—'}"),
            kpi("Обновлено", c.get("updated", run.get("updated")), "позиций принято WB"),
            kpi("Без изменений", c.get("unchanged", run.get("unchanged")), "остаток WB уже совпадал"),
            kpi("Не прошло", c.get("failed", run.get("failed")), "уходит в повторную очередь"),
            kpi("В очереди повторов", stats.get("pending"), "ждут своего прохода"),
            kpi("Размеров в WB", c.get("catalog", stats.get("catalog_count")), f"карточек: {c.get('catalog_cards', '—')}"),
            kpi("Строк в выгрузке", c.get("csv_rows"), f"позиций (склад+баркод): {c.get('csv_positions', '—')}"),
            kpi("Запросов WB за проход", c.get("requests", "—"), f"ретраев: {c.get('retries', '—')}"),
            kpi("Склады прохода", len(by_wh) or (1 if c.get("warehouse_id") else 0), wh_names),
        ]
    )
    per_warehouse = ""
    if by_wh:
        rows = "".join(
            "<tr><td class=num>{wid}</td><td>{name}</td><td class=mono>{exp}</td><td>{mode}</td>"
            "<td class=num>{read}</td><td class=num>{plan}</td><td class=num>{upd}</td>"
            "<td class=num>{unch}</td><td class=num>{failed}</td><td class=num>{pend}</td></tr>".format(
                wid=esc(w.get("warehouse_id")), name=esc(w.get("warehouse_name")),
                exp=esc(w.get("export_warehouse") or "(колонки склада нет)"), mode=esc(w.get("mode")),
                read=esc(w.get("stocks_read")), plan=esc(w.get("planned")), upd=esc(w.get("updated")),
                unch=esc((w.get("unchanged", 0) or 0) + (w.get("absent_zero", 0) or 0)),
                failed=esc(w.get("failed")), pend=esc(w.get("pending_left")),
            )
            for w in by_wh.values()
        )
        per_warehouse = (
            '<div class="card"><h2>Разбивка по складам</h2>'
            "<table><tr><th>id склада WB</th><th>название в WB</th><th>имя в выгрузке</th><th>режим</th>"
            "<th>прочитано остатков</th><th>отправлено</th><th>обновлено</th><th>без изменений</th>"
            "<th>не прошло</th><th>в очереди</th></tr>{rows}</table>"
            "<p class=muted>Остатки одного баркода на разных складах — это разные значения: "
            "дельта, очередь повторов и снимок хранятся отдельно по каждому складу.</p></div>"
        ).format(rows=rows)
    running = "" if status == "running" else ('<span class="pill info">идёт проход</span>' if snap.get("running") else "")
    return (
        '<div class="card"><div class="row"><h2>Сводка</h2>{badge}{running}'
        '<span class="muted">следующий проход: {next}</span>'
        '<form method="post" action="/actions/run"><button type="submit">Прогнать сейчас</button></form>'
        '<form method="post" action="/actions/run-full">'
        '<button type="submit" class="secondary">Прогнать полный сверочный проход</button></form></div>'
        '<div class="grid">{cards}</div></div>'
    ).format(badge=badge(status), running=running, next=esc(snap.get("next_run_at") or "—"), cards=cards) + per_warehouse


def _marking(snap: dict) -> str:
    """Блок «Маркировка Честного знака»: план поставки и лист ожидания по недостающим кодам."""
    plan = snap.get("supply_plan") or {}
    if not plan:
        return (
            '<div class="card"><h2>Маркировка (Честный знак)</h2>'
            '<p class="muted">Маркированных товаров нет (MARKED_VENDOR_CODES пуст и карточки WB не '
            "требуют КИЗ), либо проход ещё не выполнялся. Поставка не собиралась.</p></div>"
        )
    c = plan.get("counters") or {}
    if plan.get("error"):
        return (
            '<div class="card"><h2>Маркировка (Честный знак)</h2>'
            '<p><span class="pill bad">поставка не собрана</span></p><p>{msg}</p></div>'.format(
                msg=esc(plan["error"])
            )
        )
    pills = (
        '<span class="pill {cls}">{text}</span> '
    ).format(
        cls="good" if c.get("assignments") else "warn",
        text=(
            f"в поставку: {c.get('assignments')} заданий / {c.get('units')} единиц / "
            f"{c.get('codes_reserved')} кодов"
        ),
    ) + (
        f'<span class="pill {"warn" if c.get("waiting") else "good"}">лист ожидания: '
        f"{c.get('waiting')} заданий / {c.get('waiting_units')} единиц / не хватает {c.get('codes_missing')} кодов</span> "
        f'<span class="pill info">кодов без заданий: {c.get("unused_codes")}</span> '
        f'<span class="pill {"hold" if plan.get("dry_run") else "good"}">'
        f"{'поставка не создавалась (план)' if plan.get('dry_run') else 'поставка создана: ' + esc(plan.get('supply_id'))}</span>"
    )
    rows = ""
    for a in (plan.get("assignments") or [])[:50]:
        rows += (
            "<tr><td class=num>{wid}</td><td>{wname}</td><td class=mono>{exp}</td><td class=num>{cid}</td>"
            "<td class=mono>{vc}</td><td class=mono>{bc}</td><td class=num>{q}</td><td class=num>{kc}</td></tr>"
        ).format(
            wid=esc(a.get("warehouse_id")), wname=esc(a.get("warehouse_name")), exp=esc(a.get("export_warehouse")),
            cid=esc(a.get("chrt_id")), vc=esc(a.get("vendor_code")), bc=esc(a.get("barcode")),
            q=esc(a.get("qty")), kc=esc(a.get("codes_count")),
        )
    wait_rows = ""
    for w in (plan.get("waiting") or [])[:50]:
        wait_rows += (
            "<tr><td class=num>{wid}</td><td>{wname}</td><td class=num>{cid}</td><td class=mono>{vc}</td>"
            "<td class=mono>{bc}</td><td class=num>{q}</td><td class=num>{have}</td><td class=num>{miss}</td>"
            "<td>{reason}</td></tr>"
        ).format(
            wid=esc(w.get("warehouse_id")), wname=esc(w.get("warehouse_name")), cid=esc(w.get("chrt_id")),
            vc=esc(w.get("vendor_code")), bc=esc(w.get("barcode")), q=esc(w.get("qty")),
            have=esc(w.get("codes_available")), miss=esc(w.get("codes_missing")), reason=esc(w.get("reason")),
        )
    unused = ""
    for code in (plan.get("unused_codes") or [])[:20]:
        unused += (
            "<tr><td class=num>{ln}</td><td class=mono>{bc}</td><td class=mono>{gtin}</td>"
            "<td class=mono>{ser}</td><td class=mono>{ctl}</td></tr>"
        ).format(
            ln=esc(code.get("line_no")), bc=esc(code.get("barcode")), gtin=esc(code.get("gtin")),
            ser=esc(code.get("serial")), ctl=esc(code.get("control")),
        )
    table_assigned = (
        "<h2 style=\"margin-top:12px\">Что поедет</h2>"
        "<table><tr><th>склад WB</th><th>название</th><th>имя в выгрузке</th><th>chrtId</th><th>артикул</th>"
        "<th>баркод</th><th>единиц</th><th>кодов</th></tr>{rows}</table>".format(rows=rows)
        if rows
        else ""
    )
    table_wait = (
        "<h2 style=\"margin-top:12px\">Лист ожидания (кодов на все единицы не хватает)</h2>"
        "<table><tr><th>склад WB</th><th>название</th><th>chrtId</th><th>артикул</th><th>баркод</th>"
        "<th>единиц</th><th>кодов есть</th><th>не хватает</th><th>почему не едет</th></tr>{rows}</table>".format(
            rows=wait_rows
        )
        if wait_rows
        else ""
    )
    table_unused = (
        "<h2 style=\"margin-top:12px\">Коды без заданий</h2>"
        "<table><tr><th>строка файла</th><th>баркод (GTIN без нуля)</th><th>GTIN</th><th>серийный номер</th>"
        "<th>остаточный контроль (AI 93)</th></tr>{rows}</table>".format(rows=unused)
        if unused
        else ""
    )
    return (
        '<div class="card"><h2>Маркировка (Честный знак)</h2>{pills}'
        "<p class=muted>Артикулы: <code>{vc}</code>; файл кодов: <code>{path}</code>; "
        "годных кодов в файле: {total}. Задание попадает в поставку только когда кодов хватает "
        "на все его единицы: без кода задание не уедет, а частично покрытое задание заняло бы "
        "чужие коды.</p>{t1}{t2}{t3}"
        '<form method="post" action="/actions/supply" style="margin-top:8px">'
        '<button type="submit" class="secondary">Пересобрать план поставки</button></form>'
        "</div>"
    ).format(
        pills=pills, vc=esc(", ".join(plan.get("marked_vendor_codes") or []) or "—"),
        path=esc(plan.get("codes_path")), total=esc((plan.get("ledger") or {}).get("valid")),
        t1=table_assigned, t2=table_wait, t3=table_unused,
    )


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
    confirmed = snap.get("warehouses_confirmed") or {}
    links = snap.get("warehouse_links") or {}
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
            "маркированных размеров в каталоге": (snap.get("last_report") or {}).get("counters", {}).get("catalog_marked"),
            "снимок остатков, позиций": (snap.get("store_stats") or {}).get("snapshot_count"),
            "складов подтверждено": len(confirmed),
            "привязок «склад выгрузки → WB»": len(links),
            "подтверждение обнуления": (snap.get("reset_confirmed") or {}).get("signature"),
        }.items()
    )
    wh_tables = ""
    if confirmed or links:
        rows = "".join(
            "<tr><td class=num>{wid}</td><td>{name}</td><td>{by}</td><td>{at}</td></tr>".format(
                wid=esc(wid), name=esc(rec.get("name")), by=esc(rec.get("by")), at=esc(rec.get("at"))
            )
            for wid, rec in confirmed.items()
        )
        link_rows = "".join(
            "<tr><td class=mono>{key}</td><td class=num>{wid}</td></tr>".format(key=esc(k), wid=esc(v))
            for k, v in links.items()
        )
        wh_tables = (
            "<details><summary>Склады: подтверждённые и привязки имён выгрузки</summary>"
            "<table><tr><th>warehouseId</th><th>название в WB</th><th>кем подтверждён</th><th>когда</th></tr>"
            "{rows}</table>"
            "<table><tr><th>имя склада в выгрузке (нормализовано)</th><th>warehouseId</th></tr>"
            "{links}</table></details>"
        ).format(rows=rows, links=link_rows)
    raw = pretty(
        {
            k: snap.get(k)
            for k in ("gate", "warehouse_confirmed", "warehouses_confirmed", "warehouse_links",
                      "reset_confirmed", "supply_plan", "last_report")
        }
    )
    return (
        '<div class="card"><h2>Настройки, метрики и сырой отчёт</h2>'
        "<div class=row><table><tr><th>метрика</th><th>значение</th></tr>{misc}</table>"
        "<table><tr><th>хост</th><th>rps</th><th>токенов</th><th>на паузе</th></tr>{lim}</table></div>"
        "{wh}{cfg_block}"
        "<details><summary>Сырой отчёт последнего прохода (JSON)</summary><pre>{raw}</pre></details>"
        '<p class="muted">Полные тела всех запросов и ответов WB: <code>logs/wb_http.jsonl</code> '
        "(Authorization маскируется). Человекочитаемый лог: <code>logs/service.log</code>.</p></div>"
    ).format(misc=misc, lim=limits, cfg_block=f"<details><summary>Все настройки</summary><table>{cfg}</table></details>", raw=raw, wh=wh_tables)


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
    body = "".join(
        [title, _gate(snap), _summary(snap), _marking(snap), _failures(snap), _issues(snap), _history(snap), _details(snap)]
    )
    return body + "</div></body></html>"




"""Маркированные товары (Честный знак): разбор кодов маркировки и план поставки.

Остаток и код маркировки — разные сущности, поэтому они в отдельных модулях. Остаток
отвечает на вопрос «сколько лежит» (PUT /api/v3/stocks/{warehouseId}), код маркировки —
«какая именно единица едет» (поставка и её задания: POST /api/v3/supplies/...). Смешивать
их нельзя: без кода задание не уедет, но от этого остаток на складе не меняется.

Что делает модуль:
  1. разбирает файл кодов, выгруженный из Честного знака (формат GS1);
  2. сопоставляет каждый код с баркодом -> chrtId -> артикулом WB;
  3. по каждому заданию считает, хватает ли кодов на ВСЕ его единицы;
  4. собирает в поставку только задания с полным покрытием, остальные кладёт в лист
     ожидания с явной причиной. Решение заказчика от 2026-12-07: половина кода задание
     не увезёт, поэтому частично покрытые задания в поставку не идут;
  5. в WB не пишет ничего, пока SUPPLY_CREATE не включён явно (см. app/wb_client.py).

Формат кода — строка GS1 с разделителем групп \u001d (GS), двумя способами записи:

    010202451891050521xsZKCYCHAblaA<GS>93eL5g          (нескобочная, как в выгрузке ЧЗ)
    (01)02024518910505(21)xsZKCYCHAblaA(93)eL5g        (скобочная, человекочитаемая)

где AI 01 — GTIN (14 цифр), AI 21 — серийный номер средства идентификации, AI 93 —
остаточный контроль (КИУ). Баркод WB — это GTIN без ведущего нуля: GTIN 02024518910505
соответствует баркоду 2024518910505.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .csv_parser import Issue, NO_WAREHOUSE, Snapshot, decode_bytes

GS = "\u001d"  # разделитель групп GS1 (клавиатура — Ctrl+G), в файлах приходит байтом 0x1d
AI_FIXED_LENGTH = {"00": 18, "01": 14, "02": 14}
_AI_PAREN = re.compile(r"\((\d{2,4})\)")


def gtin_checksum_ok(gtin: str) -> bool:
    """Проверяет контрольную цифру GTIN по алгоритму GS1 mod-10 (веса 3/1 справа налево)."""
    if not gtin.isdigit() or len(gtin) < 8:
        return False
    total = 0
    weight = 3
    for ch in reversed(gtin[:-1]):
        total += int(ch) * weight
        weight = 1 if weight == 3 else 3
    return (10 - total % 10) % 10 == int(gtin[-1])


def barcode_from_gtin(gtin: str) -> str:
    """Баркод (SKU) WB из GTIN: EAN-13 лежит внутри GTIN-14 как младшие 13 цифр."""
    return gtin[1:] if len(gtin) == 14 and gtin.startswith("0") else gtin


def parse_gs1(line: str) -> tuple[dict[str, str], str]:
    """Разбирает строку кода на пары AI -> значение. Возвращает (dict, текст ошибки).

    Ошибкой считается и пустое значение, и повторный AI: один и тот же код нельзя закрепить
    дважды, поэтому такой код в реестр не попадает, а показывается в отчёте.
    """
    s = (line or "").strip().lstrip("\ufeff")
    if not s:
        return {}, "пустая строка"
    out: dict[str, str] = {}
    parenthesized = s[0] == "("
    i, n = 0, len(s)
    while i < n:
        if s[i] == GS:  # голый разделитель между группами — просто пропускаем
            i += 1
            continue
        if parenthesized:
            m = _AI_PAREN.match(s, i)
            if not m:
                return {}, f"не читать AI в позиции {i}: {s[i:i + 8]!r}"
            ai = m.group(1)
            i = m.end()
            length = AI_FIXED_LENGTH.get(ai)
            if length:
                value = s[i:i + length]
                i += length
            else:
                # В скобочной форме значение заканчивается следующей группой «(AI)»,
                # отдельного закрывающего скобки после значения нет.
                nxt = s.find("(", i)
                value = s[i:] if nxt < 0 else s[i:nxt]
                i = nxt if nxt >= 0 else n
        else:
            ai = s[i:i + 2]
            if not ai.isdigit():
                return {}, f"не читать AI в позиции {i}: {s[i:i + 8]!r}"
            i += 2
            length = AI_FIXED_LENGTH.get(ai)
            if length:
                value = s[i:i + length]
                i += length
            else:
                sep = s.find(GS, i)
                if sep < 0:
                    value = s[i:]
                    i = n
                else:
                    value = s[i:sep]
                    i = sep + 1
        if not value:
            return {}, f"пустое значение AI {ai}"
        if ai in out:
            return {}, f"AI {ai} встречается в коде дважды"
        out[ai] = value
    return out, ""

@dataclass
class MarkingCode:
    """Один код маркировки (КИМ/КИУ) из выгрузки Честного знака."""

    raw: str
    line_no: int | None = None
    gtin: str = ""
    serial: str = ""
    control: str = ""  # AI 93 — остаточный контроль, присутствует не всегда
    barcode: str = ""
    ok: bool = False
    error: str = ""
    note: str = ""  # предупреждение без отказа: код принят, но выгрузку стоит проверить
    reserved_for: str = ""  # заполняется при резервировании: склад + chrtId + баркод

    @property
    def identity(self) -> str:
        """Уникальность кода: GTIN + серийный номер. Остаточный контроль не отличает одну
        единицу товара от другой, поэтому в ключ идентификации не входит."""
        return f"{self.gtin}+{self.serial}" if self.gtin else self.raw

    def as_dict(self) -> dict:
        return {
            "line_no": self.line_no,
            "gtin": self.gtin,
            "barcode": self.barcode,
            "serial": self.serial,
            "control": self.control,
            "ok": self.ok,
            "error": self.error,
            "note": self.note,
            "reserved_for": self.reserved_for,
        }


def parse_code(line: str, line_no: int | None = None) -> MarkingCode:
    """Разбирает и проверяет одну строку файла кодов маркировки."""
    raw = (line or "").rstrip("\r\n")
    code = MarkingCode(raw=raw, line_no=line_no)
    ais, err = parse_gs1(raw)
    if err:
        code.error = err
        return code
    gtin = ais.get("01", "")
    if not gtin:
        code.error = "в коде нет AI 01 (GTIN)"
        return code
    if len(gtin) != 14 or not gtin.isdigit():
        code.error = f"GTIN должен содержать ровно 14 цифр, а не {gtin!r}"
        return code
    if not gtin_checksum_ok(gtin):
        code.error = f"неверная контрольная цифра GTIN {gtin}"
        return code
    serial = ais.get("21", "")
    if not serial:
        code.error = "в коде нет AI 21 (серийный номер средства идентификации)"
        return code
    code.gtin = gtin
    code.serial = serial
    code.control = ais.get("93", "")
    code.barcode = barcode_from_gtin(gtin)
    code.ok = True
    if "(" not in raw and GS not in raw and len(serial) > 12:
        # Нескобочная запись без разделителя GS: AI 21 и AI 93 сливаются в одно значение.
        # Код принимаем (серийный номер прочитан целиком), но молчать об этом нельзя.
        code.note = (
            "разделитель групп GS (\\u001d) в строке не найден: значения AI 21 и AI 93 могли слиться "
            "в одно — проверьте, как Честный знак выгрузил файл"
        )
    return code


@dataclass
class CodeLedger:
    """Реестр выгруженных кодов маркировки: что есть, что годно и что уже зарезервировано."""

    path: str = ""
    exists: bool = False
    codes: list[MarkingCode] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)
    by_barcode: dict[str, list[MarkingCode]] = field(default_factory=dict)

    @property
    def valid(self) -> list[MarkingCode]:
        return [c for c in self.codes if c.ok]

    @property
    def broken(self) -> list[MarkingCode]:
        return [c for c in self.codes if not c.ok]

    def available(self, barcode: str) -> list[MarkingCode]:
        """Свободные (ещё не зарезервированные) коды баркода."""
        return [c for c in self.by_barcode.get(barcode, []) if c.ok and not c.reserved_for]

    def reserve(self, barcode: str, qty: int, label: str) -> list[MarkingCode]:
        """Закрепляет qty кодов за позицией. Возвращает реально зарезервированные коды."""
        taken = self.available(barcode)[: max(0, int(qty))]
        for code in taken:
            code.reserved_for = label
        return taken

    def release(self, barcode: str, codes: list[MarkingCode]) -> None:
        by_id = {c.identity for c in codes}
        for code in self.by_barcode.get(barcode, []):
            if code.identity in by_id:
                code.reserved_for = ""

    def unused(self) -> list[MarkingCode]:
        """Годные коды, которые так и не были закреплены за заданием."""
        return [c for c in self.valid if not c.reserved_for]

    def counts(self) -> dict:
        return {
            "exists": self.exists,
            "total": len(self.codes),
            "valid": len(self.valid),
            "broken": len(self.broken),
            "reserved": sum(1 for c in self.codes if c.reserved_for),
            "unused": len(self.unused()),
            "barcodes": {b: len(v) for b, v in sorted(self.by_barcode.items())},
        }


def load_codes(path: Path | str) -> CodeLedger:
    """Читает файл кодов маркировки (по одному коду в строке) и строит реестр.

    Отсутствующий файл — не ошибка данных, а отдельный случай: собрать маркированные
    задания в поставку нельзя, и отчёт говорит об этом прямо. Дубликаты кодов отбрасываются:
    один и тот же КИМ нельзя закрепить за двумя единицами товара.
    """
    ledger = CodeLedger(path=str(path))
    p = Path(path)
    if not p.is_file():
        ledger.issues.append(
            Issue(
                "MARKING_NO_CODES",
                f"Файл кодов маркировки не найден: {p}. Маркированные задания в поставку не пойдут",
            )
        )
        return ledger
    try:
        data = p.read_bytes()
    except OSError as exc:
        ledger.issues.append(
            Issue("MARKING_NO_CODES", f"Файл кодов маркировки не читается ({p}): {exc}")
        )
        return ledger
    ledger.exists = True
    text, enc = decode_bytes(data)
    # Разбиваем строго по переводам строки: str.splitlines() считает разделителями GS1
    # \u001c..\u001e тоже, и каждый код маркировки распался бы на две несуществующие строки.
    lines = re.split(r"\r\n|\r|\n", text)
    seen: dict[str, int] = {}
    for idx, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        code = parse_code(line, idx)
        ledger.codes.append(code)
        if not code.ok:
            ledger.issues.append(
                Issue(
                    "MARKING_CODE_INVALID",
                    f"Код маркировки не разбирается: {code.error}",
                    code.barcode,
                    idx,
                    line.strip(),
                )
            )
            continue
        if code.identity in seen:
            ledger.issues.append(
                Issue(
                    "MARKING_CODE_DUPLICATE",
                    f"Такой же код уже был в строке {seen[code.identity]}: закрепить его дважды нельзя, "
                    "этот экземпляр отброшен",
                    code.barcode,
                    idx,
                    line.strip(),
                )
            )
            continue
        seen[code.identity] = idx
        ledger.by_barcode.setdefault(code.barcode, []).append(code)
        if code.note:
            ledger.issues.append(
                Issue("MARKING_CODE_SUSPECT", code.note, code.barcode, idx, line.strip())
            )
    if not ledger.valid:
        ledger.issues.append(
            Issue("MARKING_NO_CODES", f"В файле {p} нет ни одного годного кода маркировки", raw=enc)
        )
    return ledger

@dataclass
class SupplyAssignment:
    """Задание поставки по маркированному товару, полностью обеспеченное кодами маркировки."""

    warehouse_id: int
    warehouse_name: str
    export_warehouse: str
    chrt_id: int
    nm_id: int | None
    vendor_code: str
    barcode: str
    qty: int
    codes: list[str] = field(default_factory=list)
    assignement_id: int | None = None  # id задания, когда WB его прислал (GET .../assignements)
    sc_id: int | None = None            # scId товара в поставке

    def as_dict(self) -> dict:
        return {
            "warehouse_id": self.warehouse_id,
            "warehouse_name": self.warehouse_name,
            "export_warehouse": self.export_warehouse,
            "chrt_id": self.chrt_id,
            "nm_id": self.nm_id,
            "vendor_code": self.vendor_code,
            "barcode": self.barcode,
            "qty": self.qty,
            "codes": self.codes,
            "codes_count": len(self.codes),
            "assignement_id": self.assignement_id,
            "sc_id": self.sc_id,
        }


@dataclass
class WaitingAssignment:
    """Задание, которое в поставку НЕ вошло: кодов на все его единицы не хватает."""

    warehouse_id: int
    warehouse_name: str
    export_warehouse: str
    chrt_id: int
    nm_id: int | None
    vendor_code: str
    barcode: str
    qty: int
    codes_available: int
    kind: str
    reason: str

    def as_dict(self) -> dict:
        return {
            "warehouse_id": self.warehouse_id,
            "warehouse_name": self.warehouse_name,
            "export_warehouse": self.export_warehouse,
            "chrt_id": self.chrt_id,
            "nm_id": self.nm_id,
            "vendor_code": self.vendor_code,
            "barcode": self.barcode,
            "qty": self.qty,
            "codes_available": self.codes_available,
            "codes_missing": max(0, self.qty - self.codes_available),
            "kind": self.kind,
            "reason": self.reason,
        }


@dataclass
class SupplyPlan:
    """Итог сборки поставки: что поедет, что ждёт коды и какие коды остались без дела."""

    assignments: list[SupplyAssignment] = field(default_factory=list)
    waiting: list[WaitingAssignment] = field(default_factory=list)
    unused_codes: list[MarkingCode] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)
    marked_vendor_codes: list[str] = field(default_factory=list)
    ledger_counts: dict = field(default_factory=dict)
    dry_run: bool = True
    supply_id: str = ""
    codes_path: str = ""

    def counters(self) -> dict:
        return {
            "assignments": len(self.assignments),
            "units": sum(a.qty for a in self.assignments),
            "codes_reserved": sum(len(a.codes) for a in self.assignments),
            "waiting": len(self.waiting),
            "waiting_units": sum(w.qty for w in self.waiting),
            "codes_missing": sum(max(0, w.qty - w.codes_available) for w in self.waiting),
            "unused_codes": len(self.unused_codes),
            "codes_total": self.ledger_counts.get("valid", 0),
            "warehouses": sorted({a.warehouse_id for a in self.assignments}),
            "vendor_codes": sorted({a.vendor_code for a in self.assignments}),
        }

    def as_dict(self) -> dict:
        return {
            "dry_run": self.dry_run,
            "supply_id": self.supply_id,
            "codes_path": self.codes_path,
            "marked_vendor_codes": self.marked_vendor_codes,
            "counters": self.counters(),
            "ledger": self.ledger_counts,
            "assignments": [a.as_dict() for a in self.assignments],
            "waiting": [w.as_dict() for w in self.waiting],
            "unused_codes": [c.as_dict() for c in self.unused_codes],
            "issues": [i.as_dict() for i in self.issues],
        }


def build_supply_plan(settings, catalog, snapshot, targets, ledger: CodeLedger | None = None) -> SupplyPlan:
    """Собирает маркированные задания в план поставки (остальные — в лист ожидания).

    Аргументы:
      * settings — Settings (marked_vendor_codes, supply_create, marking_codes_path);
      * catalog — app.sync_service.Catalog: баркод <-> chrtId, артикул, признак маркировки;
      * snapshot — app.csv_parser.Snapshot: остатки выгрузки, разложенные по складам;
      * targets — список app.sync_service.WarehouseTarget (склад WB + имя в выгрузке);
      * ledger — готовый реестр кодов (передаётся в тестах), иначе читается MARKING_CODES_PATH.

    Задание включается в поставку ТОЛЬКО если свободных кодов хватает на все его единицы.
    Частично покрытые задания уходят в лист ожидания с причиной: без кода они всё равно не
    уедут, а занять код «про запас» означало бы лишить его другое задание.
    """
    plan = SupplyPlan(
        marked_vendor_codes=list(settings.marked_vendor_codes),
        dry_run=not settings.supply_create,
        codes_path=str(settings.marking_codes_path),
    )
    if ledger is None:
        ledger = load_codes(settings.marking_codes_path)
    plan.ledger_counts = ledger.counts()
    plan.issues.extend(ledger.issues)

    if not settings.marked_set and not catalog.marked_chrts:
        plan.issues.append(
            Issue(
                "MARKING_NOT_REQUIRED",
                "MARKED_VENDOR_CODES пуст и карточки WB не сигнаизируют маркировку (needKiz/kizMarked): "
                "собирать в поставку нечего",
            )
        )
        return plan

    for target in targets:
        items = snapshot.items_for(target.export_name)
        if not items:
            continue
        for barcode in sorted(items):
            item = items[barcode]
            for cid in catalog.sku_to_chrts.get(barcode, []):
                vendor = catalog.chrt_to_vendor.get(cid, "")
                if not (settings.is_marked(vendor) or catalog.is_marked(cid)):
                    continue
                qty = int(item.amount or 0)
                base = (int(target.warehouse_id), target.warehouse_name, target.export_name, int(cid))
                nm = catalog.chrt_to_nm.get(cid)
                free = len(ledger.available(barcode))
                if qty <= 0:
                    plan.waiting.append(
                        WaitingAssignment(*base, nm_id=nm, vendor_code=vendor, barcode=barcode, qty=qty,
                                          codes_available=free, kind="MARKING_ZERO_QTY",
                                          reason="остаток 0: задания на отгрузку нет, коды не расходуются")
                    )
                    plan.issues.append(
                        Issue("MARKING_ZERO_QTY", "Остаток 0: задание не формируется, коды не расходуются",
                              barcode, item.line_no, item.raw, qty, target.export_name)
                    )
                    continue
                if free < qty:
                    kind = "MARKING_NO_CODES" if free == 0 else "MARKING_SHORTAGE"
                    reason = (
                        f"нужно {qty} кодов маркировки, свободных кодов {free}"
                        + (" — в файле Честного знака для этого баркода нет ни одного" if free == 0 else "")
                        + f", не хватает {qty - free}"
                    )
                    plan.waiting.append(
                        WaitingAssignment(*base, nm_id=nm, vendor_code=vendor, barcode=barcode, qty=qty,
                                          codes_available=free, kind=kind, reason=reason)
                    )
                    plan.issues.append(Issue(kind, reason, barcode, item.line_no, item.raw, qty, target.export_name))
                    continue
                taken = ledger.reserve(barcode, qty, f"{target.warehouse_id}:{cid}:{barcode}")
                plan.assignments.append(
                    SupplyAssignment(*base, nm_id=nm, vendor_code=vendor, barcode=barcode, qty=qty,
                                     codes=[c.raw for c in taken])
                )
                plan.issues.append(
                    Issue("MARKING_SUPPLY_PLANNED",
                          f"Задание включено в план поставки: {qty} ед., закреплено {len(taken)} кодов",
                          barcode, item.line_no, item.raw, qty, target.export_name)
                )

    for code in ledger.unused():
        chrts = catalog.sku_to_chrts.get(code.barcode, [])
        vendors = sorted({catalog.chrt_to_vendor.get(cid, "") for cid in chrts} - {""})
        if not chrts:
            reason = "GTIN кода не найден среди карточек WB — код некуда закрепить"
        elif not any(
            settings.is_marked(catalog.chrt_to_vendor.get(cid, "")) or catalog.is_marked(cid) for cid in chrts
        ):
            reason = (
                f"артикул {', '.join(vendors) or '?'} не помечен как маркированный (MARKED_VENDOR_CODES) "
                "и карточка WB не требует КИЗ: заданий по нему нет"
            )
        else:
            reason = "кодов больше, чем единиц в заданиях: избыток не закрепляется и остаётся в Честном знаке"
        plan.unused_codes.append(code)
        plan.issues.append(Issue("MARKING_CODE_UNUSED", reason, code.barcode, code.line_no, code.raw))

    if not plan.assignments:
        missing = sum(max(0, w.qty - w.codes_available) for w in plan.waiting)
        plan.issues.append(
            Issue(
                "MARKING_SUPPLY_NOT_CREATED",
                f"Ни одно маркированное задание не обеспечено кодами полностью, поэтому в поставку не идёт "
                f"ничего: в листе ожидания {len(plan.waiting)} заданий, не хватает {missing} кодов. "
                "Выгрузите недостающие коды из Честного знака и запустите сборку снова.",
            )
        )
    return plan


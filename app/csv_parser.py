"""Чтение и валидация выгрузки складской программы.

Поддерживаются два формата выгрузки (разделитель определяется автоматически, кодировка —
UTF-8 / UTF-8-BOM / CP1251):

    баркод;склад;остаток    — текущий формат: одна складская программа ведёт остатки
                              по нескольким складам, поэтому появилась колонка «склад»
    баркод;остаток          — прежний формат (одна складская точка), поддержан полностью

Номера колонок определяются по строке заголовка (имена ищутся среди русских и английских
синонимов, порядок колонок произвольный). Если заголовка нет или он не разобрать,
применяется прежняя позиционная схема: 1-я колонка — баркод, 2-я — остаток.

Правила нормализации остатков (согласованы с заказчиком):
  * пустое, нечисловое или отрицательное значение -> остаток 0 и ошибка в отчёт;
  * дробное положительное значение -> округление вниз (floor) и предупреждение в отчёт;
  * значение больше WB_MAX_AMOUNT -> ограничение сверху и предупреждение;
  * повтор строки с тем же баркодом на ТОМ ЖЕ складе и тем же остатком -> схлопывается;
  * повтор строки с тем же баркодом на том же складе, но ДРУГИМ остатком -> 0 и ошибка;
  * тот же баркод на РАЗНЫХ складах — не конфликт: это остатки одного товара в двух
    местах хранения, они хранятся раздельно и уходят на разные склады WB.

Ничего не теряется молча: каждая проблемная строка превращается в Issue, который уходит
в лог и на страницу мониторинга с номером строки, сырым значением, складом и применённым итогом.
"""
from __future__ import annotations

import csv
import hashlib
import io
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

SEVERITY: dict[str, str] = {
    "EMPTY_VALUE": "error",
    "INVALID_VALUE": "error",
    "NEGATIVE": "error",
    "MISSING_COLUMN": "error",
    "EMPTY_BARCODE": "error",
    "DUPLICATE_CONFLICT": "error",
    "CHRT_CONFLICT": "error",
    "SKU_NOT_IN_CATALOG": "error",
    "RESET_ALL": "error",
    "WAREHOUSE_GATE": "error",
    "WAREHOUSE_EMPTY": "error",
    "WAREHOUSE_UNKNOWN": "error",
    "CSV_LOCKED": "error",
    "CSV_REREAD_OK": "info",
    "SHRINK_DETECTED": "error",
    "REQUEST_BUDGET_EXCEEDED": "error",
    "FRACTION_FLOORED": "warning",
    "CLAMPED": "warning",
    "SUSPICIOUS_BARCODE": "warning",
    "NOT_IN_EXPORT": "warning",
    "STOCKS_READ_FAILED": "warning",
    "CATALOG_FROM_CACHE": "info",
    "EXTRA_COLUMNS": "info",
    "EMPTY_LINE": "info",
    "HEADER_SKIPPED": "info",
    "DUPLICATE_SAME": "info",
    "DECODE_REPLACED": "warning",
    "WAREHOUSE_COLUMN": "info",
    # Маркированные товары (Честный знак): код обязателен на каждую единицу задания
    "MARKING_NO_CODES": "error",
    "MARKING_SHORTAGE": "error",
    "MARKING_CODE_INVALID": "error",
    "MARKING_CODE_SUSPECT": "warning",
    "MARKING_CODE_DUPLICATE": "error",
    "MARKING_CODE_UNUSED": "warning",
    "MARKING_ZERO_QTY": "info",
    "MARKING_SUPPLY_PLANNED": "info",
    "MARKING_NOT_REQUIRED": "info",
    "MARKING_SUPPLY_NOT_CREATED": "warning",
}

# Название склада в выгрузке отсутствует (или колонки «склад» нет вовсе). Этот ключ
# никогда не сопоставляется с реальным складом WB, кроме случая «колонки нет всего».
NO_WAREHOUSE = ""


@dataclass
class Issue:
    """Одна запись о проблеме данных или об отказе обновления."""

    kind: str
    message: str = ""
    barcode: str = ""
    line_no: int | None = None
    raw: str = ""
    applied: int | None = None
    warehouse: str = ""

    @property
    def severity(self) -> str:
        return SEVERITY.get(self.kind, "info")

    def as_dict(self) -> dict:
        return {
            "kind": self.kind,
            "severity": self.severity,
            "message": self.message,
            "barcode": self.barcode,
            "line_no": self.line_no,
            "raw": self.raw,
            "applied": self.applied,
            "warehouse": self.warehouse,
        }


@dataclass
class StockItem:
    barcode: str
    amount: int
    raw: str = ""
    line_no: int | None = None
    coerced: bool = False
    conflict: bool = False
    warehouse: str = NO_WAREHOUSE


@dataclass
class Snapshot:
    """Результат чтения выгрузки: файл + разобранные остатки (по складам) + все проблемы."""

    path: str = ""
    exists: bool = False
    empty: bool = True
    blocked: bool = False
    size: int = 0
    mtime: str = ""
    sha256: str = ""
    encoding: str = ""
    delimiter: str = ";"
    columns: dict[str, int | None] = field(default_factory=dict)
    has_warehouse_column: bool = False
    rows_total: int = 0
    rows_data: int = 0
    header_skipped: bool = False
    stocks: dict[str, dict[str, StockItem]] = field(default_factory=dict)
    issues: list[Issue] = field(default_factory=list)
    error: str = ""

    @property
    def usable(self) -> bool:
        """Файл прочитан и в нём есть хотя бы одна валидная позиция."""
        return self.exists and not self.empty and any(self.stocks.values())

    @property
    def warehouse_names(self) -> list[str]:
        """Реальные названия складов из колонки «склад» (без NO_WAREHOUSE), по алфавиту."""
        return sorted(name for name in self.stocks if name != NO_WAREHOUSE and self.stocks[name])

    def items_for(self, warehouse: str) -> dict[str, StockItem]:
        """Остатки одного склада по имени из выгрузки; пустой dict, если склада нет в файле."""
        return self.stocks.get(warehouse or NO_WAREHOUSE, {})

    def scoped_issues(self, warehouse: str) -> list[Issue]:
        """Проблемы данных, относящиеся к одному складу (глобальные — заголовки, декодирование)."""
        keep_global = {"HEADER_SKIPPED", "WAREHOUSE_COLUMN", "DECODE_REPLACED", "EMPTY_VALUE"}
        wh = warehouse or NO_WAREHOUSE
        out: list[Issue] = []
        for iss in self.issues:
            if iss.kind in keep_global and not iss.barcode:
                out.append(iss)
            elif iss.warehouse == wh:
                out.append(iss)
        return out

    @property
    def positions(self) -> int:
        """Сколько пар (склад, баркод) разобрал парсер."""
        return sum(len(items) for items in self.stocks.values())

    def total_amount(self, warehouse: str | None = None) -> int:
        items = self.items_for(warehouse) if warehouse is not None else (
            {b: it for bucket in self.stocks.values() for b, it in bucket.items()}
        )
        return sum(it.amount for it in items.values())

    def counts(self) -> dict:
        sev = {"error": 0, "warning": 0, "info": 0}
        for iss in self.issues:
            sev[iss.severity] = sev.get(iss.severity, 0) + 1
        return {
            "exists": self.exists,
            "empty": self.empty,
            "blocked": self.blocked,
            "size": self.size,
            "rows_total": self.rows_total,
            "rows_data": self.rows_data,
            "positions": self.positions,
            "has_warehouse_column": self.has_warehouse_column,
            "warehouses": {name: len(items) for name, items in self.stocks.items() if items},
            "coerced": sum(1 for b in self.stocks.values() for it in b.values() if it.coerced),
            "conflicts": sum(1 for b in self.stocks.values() for it in b.values() if it.conflict),
            "issues": len(self.issues),
            "issues_by_severity": sev,
        }

    def signature(self) -> str:
        return f"{self.size}:{self.mtime}:{self.sha256[:16]}"


def decode_bytes(data: bytes) -> tuple[str, str]:
    """Определяет кодировку выгрузки: UTF-8 (в т.ч. с BOM), иначе cp1251."""
    if data.startswith(b"\xef\xbb\xbf"):
        return data.decode("utf-8-sig", errors="replace"), "utf-8-sig"
    for enc in ("utf-8", "cp1251"):
        try:
            return data.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace"), "utf-8(errors=replaced)"


def detect_delimiter(first_line: str) -> str:
    scores = {d: first_line.count(d) for d in (";", ",", "\t", "|")}
    best = max(scores, key=lambda d: scores[d])
    return best if scores[best] > 0 else ";"


_INT_RE = re.compile(r"^[+-]?\d+$")
_DEC_RE = re.compile(r"^([+-]?)(\d+)[.,](\d+)$")


def parse_amount(raw_value: str, max_amount: int) -> tuple[int, str | None, str]:
    """Превращает сырое значение остатка в безопасный целый остаток.

    Возвращает (итог, вид проблемы, сообщение). Вид проблемы = None, если значение чистое.
    """
    s = (raw_value or "").strip().replace("\u00a0", "").replace(" ", "")
    if s == "":
        return 0, "EMPTY_VALUE", "Пустое значение остатка -> 0"
    m = _DEC_RE.match(s)
    if m:
        if m.group(1) == "-":
            return 0, "NEGATIVE", f"Отрицательный дробный остаток {raw_value!r} -> 0"
        value = int(m.group(2))
        if value > max_amount:
            return max_amount, "CLAMPED", f"Остаток {raw_value!r} > {max_amount}, ограничен сверху"
        return value, "FRACTION_FLOORED", f"Дробный остаток {raw_value!r} округлён вниз до {value}"
    if _INT_RE.match(s):
        n = int(s)
        if n < 0:
            return 0, "NEGATIVE", f"Отрицательный остаток {raw_value!r} -> 0"
        if n > max_amount:
            return max_amount, "CLAMPED", f"Остаток {raw_value!r} > {max_amount}, ограничен сверху"
        return n, None, ""
    return 0, "INVALID_VALUE", f"Не числовое значение остатка {raw_value!r} -> 0"


_BARCODE_HEADERS = {"баркод", "barcode", "bar-code", "штрихкод", "ean", "sku", "артикул"}
_AMOUNT_HEADERS = {"остаток", "количество", "колво", "кол-во", "qty", "quantity", "stock", "amount", "free"}
_WAREHOUSE_HEADERS = {"склад", "warehouse", "место", "филиал", "office"}
POSITIONAL_COLUMNS: dict[str, int | None] = {"barcode": 0, "amount": 1, "warehouse": None}


def _norm_header(cell: str) -> str:
    s = (cell or "").strip().casefold().replace("ё", "е")
    return "".join(ch for ch in s if ch.isalnum())


def detect_columns(header: list[str]) -> dict[str, int | None]:
    """Определяет номера колонок по строке заголовка («баркод;склад;остаток»).

    Порядок колонок произвольный, лишние игнорируются (и видны в EXTRA_COLUMNS). Если баркод
    или остаток найти не удалось, возвращается пустой dict — тогда применяется прежняя
    позиционная схема, и поведение для выгрузок без заголовка не меняется.
    """
    found: dict[str, int | None] = {}
    for idx, cell in enumerate(header):
        name = _norm_header(cell)
        if not name:
            continue
        if name in _BARCODE_HEADERS and "barcode" not in found:
            found["barcode"] = idx
        elif name in _AMOUNT_HEADERS and "amount" not in found:
            found["amount"] = idx
        elif name in _WAREHOUSE_HEADERS and "warehouse" not in found:
            found["warehouse"] = idx
    if "barcode" not in found or "amount" not in found or found["barcode"] == found["amount"]:
        return {}
    found.setdefault("warehouse", None)
    return found


def parse_csv_bytes(data: bytes, path: Path | str = "", max_amount: int = 100000) -> Snapshot:
    """Разбирает содержимое выгрузки в безопасные остатки (по складам) + список проблем."""
    snap = Snapshot(path=str(path), exists=True)
    snap.size = len(data)
    snap.sha256 = hashlib.sha256(data).hexdigest()
    if not data or not data.strip():
        snap.empty = True
        snap.issues.append(Issue("EMPTY_VALUE", "Файл выгрузки пустой — остатки будут обнулены"))
        return snap

    text, enc = decode_bytes(data)
    snap.encoding = enc
    if "replaced" in enc:
        snap.issues.append(Issue("DECODE_REPLACED", "Не удалось декодировать файл, повреждённые байты заменены"))
    lines = text.splitlines()
    delim = detect_delimiter(lines[0])
    snap.delimiter = delim

    stocks: dict[str, dict[str, StockItem]] = {}
    issues: list[Issue] = []
    columns: dict[str, int | None] = {}
    rows_total = 0
    rows_data = 0
    header_skipped = False

    reader = csv.reader(io.StringIO(text), delimiter=delim, quotechar='"', skipinitialspace=True)
    for idx, row in enumerate(reader, start=1):
        cells = [c.strip() for c in row]
        if not any(cells):
            issues.append(Issue("EMPTY_LINE", "Пустая строка в выгрузке", line_no=idx))
            continue
        rows_total += 1
        raw_joined = delim.join(cells)

        if idx == 1 and not cells[0].isdigit():
            header_skipped = True
            columns = detect_columns(cells)
            snap.has_warehouse_column = columns.get("warehouse") is not None
            issues.append(
                Issue(
                    "HEADER_SKIPPED",
                    f"Первая строка — заголовок: {raw_joined!r}"
                    + (
                        f", колонки: {columns}"
                        if columns
                        else " (имена не разобрать, применяю позиционную схему)"
                    ),
                    line_no=1,
                    raw=raw_joined,
                )
            )
            continue

        if not columns:
            columns = dict(POSITIONAL_COLUMNS)
        bc_i = columns.get("barcode") if columns.get("barcode") is not None else 0
        am_i = columns.get("amount") if columns.get("amount") is not None else 1
        wh_i = columns.get("warehouse")

        barcode = cells[bc_i] if bc_i < len(cells) else ""
        warehouse = cells[wh_i].strip() if wh_i is not None and wh_i < len(cells) else NO_WAREHOUSE

        if am_i >= len(cells) or am_i == bc_i:
            issues.append(
                Issue(
                    "MISSING_COLUMN", "В строке нет столбца остатка -> 0", barcode, idx, raw_joined, 0, warehouse
                )
            )
            raw_value = ""
        else:
            raw_value = cells[am_i]

        known = {bc_i, am_i} | ({wh_i} if wh_i is not None else set())
        extra = [c for i, c in enumerate(cells) if i not in known and c]
        if extra:
            issues.append(
                Issue(
                    "EXTRA_COLUMNS",
                    f"Лишние столбцы {extra!r}: баркод из столбца {bc_i + 1}, остаток из столбца {am_i + 1}",
                    barcode,
                    idx,
                    raw_joined,
                    None,
                    warehouse,
                )
            )
        if not barcode:
            issues.append(
                Issue("EMPTY_BARCODE", "Пустой баркод, строка пропущена", line_no=idx, raw=raw_joined, warehouse=warehouse)
            )
            continue
        if not barcode.isdigit():
            issues.append(
                Issue("SUSPICIOUS_BARCODE", "Баркод содержит нецифровые символы", barcode, idx, raw_joined, None, warehouse)
            )
        if wh_i is not None and not warehouse:
            issues.append(
                Issue(
                    "WAREHOUSE_EMPTY",
                    "Пустое название склада: строку некуда отнести, в план ни одного склада она не попадёт",
                    barcode,
                    idx,
                    raw_joined,
                    None,
                    warehouse,
                )
            )

        amount, kind, msg = parse_amount(raw_value, max_amount)
        rows_data += 1
        bucket = stocks.setdefault(warehouse, {})
        prev = bucket.get(barcode)
        if prev is None:
            bucket[barcode] = StockItem(
                barcode, amount, raw_value, idx, coerced=kind is not None, warehouse=warehouse
            )
            if kind:
                issues.append(Issue(kind, msg, barcode, idx, raw_value, amount, warehouse))
            continue

        if prev.amount != amount:
            prev.amount = 0
            prev.coerced = True
            prev.conflict = True
            issues.append(
                Issue(
                    "DUPLICATE_CONFLICT",
                    f"Баркод повторно встречается на складе {warehouse or '(название пустое)'} с другим остатком: "
                    f"строка {prev.line_no} = {prev.raw!r}, строка {idx} = {raw_value!r}. "
                    "Однозначного значения нет -> отправляем 0",
                    barcode,
                    idx,
                    raw_value,
                    0,
                    warehouse,
                )
            )
        else:
            issues.append(
                Issue(
                    "DUPLICATE_SAME",
                    f"Дубль строки со складом {warehouse or '(название пустое)'} и тем же остатком "
                    f"{raw_value!r} (строка {prev.line_no}), схлопнут",
                    barcode,
                    idx,
                    raw_value,
                    amount,
                    warehouse,
                )
            )

    snap.rows_total = rows_total
    snap.rows_data = rows_data
    snap.header_skipped = header_skipped
    snap.columns = columns if columns else dict(POSITIONAL_COLUMNS)
    snap.stocks = stocks
    snap.issues = issues + snap.issues
    snap.empty = rows_data == 0 or not any(stocks.values())
    if snap.has_warehouse_column:
        names = ", ".join(snap.warehouse_names) or "названий складов не найдено"
        snap.issues.append(
            Issue(
                "WAREHOUSE_COLUMN",
                f"Колонка «склад» найдена, остатки разложены по складам: {names}. Один и тот же баркод "
                "на разных складах — не конфликт, это разные места хранения",
            )
        )
    if snap.empty:
        snap.issues.append(
            Issue("EMPTY_VALUE", "В выгрузке нет ни одной годной строки — остатки будут обнулены")
        )
    return snap


def read_csv_file(path: Path | str, max_amount: int = 100000) -> Snapshot:
    """Синхронно читает файл и разбирает его. Ошибки ввода превращает в Snapshot, не бросая исключение.

    Различает три исхода, потому что они требуют разного решения:
      * файла нет            -> exists=False, empty=True  -> по ТЗ остатки обнуляются;
      * файл есть и пуст     -> exists=True, empty=True   -> по ТЗ остатки обнуляются;
      * файл есть, но не читается (его держит складская программа при перезаписи)
                             -> exists=True, blocked=True -> обнулять НЕЛЬЗЯ, проход пропускается.
    """
    p = Path(path)
    try:
        stat = p.stat()
    except FileNotFoundError:
        return Snapshot(path=str(p), exists=False, empty=True, error="Файл выгрузки не найден")
    except OSError as exc:
        return Snapshot(
            path=str(p), exists=True, empty=True, blocked=True, error=f"Файл выгрузки недоступен для stat: {exc}"
        )
    try:
        data = p.read_bytes()
    except OSError as exc:
        return Snapshot(
            path=str(p),
            exists=True,
            empty=True,
            blocked=True,
            size=stat.st_size,
            mtime=datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).astimezone().isoformat(timespec="seconds"),
            error=f"Файл существует, но не читается (возможно, блокируется складской программой): {exc}",
        )
    snap = parse_csv_bytes(data, p, max_amount)
    snap.mtime = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).astimezone().isoformat(timespec="seconds")
    return snap


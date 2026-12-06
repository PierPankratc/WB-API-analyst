"""Чтение и валидация выгрузки складской программы (stocks.csv: «баркод;остаток»).

Правила нормализации остатков (согласованы с заказчиком):
  * пустое, нечисловое или отрицательное значение -> остаток 0 и ошибка в отчёт;
  * дробное положительное значение -> округление вниз (floor) и предупреждение в отчёт;
  * значение больше WB_MAX_AMOUNT -> ограничение сверху и предупреждение;
  * повтор строки с тем же баркодом и тем же остатком -> схлопывается (информационно);
  * повтор строки с тем же баркодом, но ДРУГИМ остатком -> остаток 0 и ошибка в отчёт.

Ничего не теряется молча: каждая проблемная строка превращается в Issue, который уходит
в лог и на страницу мониторинга с номером строки, сырым значением и применённым итогом.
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
}


@dataclass
class Issue:
    """Одна запись о проблеме данных или об отказе обновления."""

    kind: str
    message: str = ""
    barcode: str = ""
    line_no: int | None = None
    raw: str = ""
    applied: int | None = None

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
        }


@dataclass
class StockItem:
    barcode: str
    amount: int
    raw: str = ""
    line_no: int | None = None
    coerced: bool = False
    conflict: bool = False


@dataclass
class Snapshot:
    """Результат чтения выгрузки: файл + разобранные остатки + все найденные проблемы."""

    path: str = ""
    exists: bool = False
    empty: bool = True
    blocked: bool = False
    size: int = 0
    mtime: str = ""
    sha256: str = ""
    encoding: str = ""
    delimiter: str = ";"
    rows_total: int = 0
    rows_data: int = 0
    header_skipped: bool = False
    items: dict[str, StockItem] = field(default_factory=dict)
    issues: list[Issue] = field(default_factory=list)
    error: str = ""

    @property
    def usable(self) -> bool:
        """Файл прочитан и в нём есть хотя бы одна валидная позиция."""
        return self.exists and not self.empty and bool(self.items)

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
            "items": len(self.items),
            "coerced": sum(1 for it in self.items.values() if it.coerced),
            "conflicts": sum(1 for it in self.items.values() if it.conflict),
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


def parse_csv_bytes(data: bytes, path: Path | str = "", max_amount: int = 100000) -> Snapshot:
    """Разбирает содержимое выгрузки в безопасные остатки + список найденных проблем."""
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

    items: dict[str, StockItem] = {}
    issues: list[Issue] = []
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
        barcode = cells[0]
        raw_joined = delim.join(cells)

        if idx == 1 and not barcode.isdigit():
            header_skipped = True
            issues.append(
                Issue("HEADER_SKIPPED", f"Первая строка похожа на заголовок: {raw_joined!r}", line_no=1, raw=raw_joined)
            )
            continue

        if len(cells) < 2:
            issues.append(
                Issue("MISSING_COLUMN", "В строке нет столбца остатка -> 0", barcode, idx, raw_joined, 0)
            )
            raw_value = ""
        else:
            raw_value = cells[1]
        if len(cells) > 2:
            issues.append(
                Issue(
                    "EXTRA_COLUMNS",
                    f"Лишние столбцы {cells[2:]!r}: остаток берём из второго столбца",
                    barcode,
                    idx,
                    raw_joined,
                )
            )
        if not barcode:
            issues.append(Issue("EMPTY_BARCODE", "Пустой баркод, строка пропущена", line_no=idx, raw=raw_joined))
            continue
        if not barcode.isdigit():
            issues.append(
                Issue("SUSPICIOUS_BARCODE", "Баркод содержит нецифровые символы", barcode, idx, raw_joined)
            )

        amount, kind, msg = parse_amount(raw_value, max_amount)
        rows_data += 1
        prev = items.get(barcode)
        if prev is None:
            items[barcode] = StockItem(barcode, amount, raw_value, idx, coerced=kind is not None)
            if kind:
                issues.append(Issue(kind, msg, barcode, idx, raw_value, amount))
            continue

        if prev.amount != amount:
            prev.amount = 0
            prev.coerced = True
            prev.conflict = True
            issues.append(
                Issue(
                    "DUPLICATE_CONFLICT",
                    f"Баркод повторно встречается с другим остатком: строка {prev.line_no} = {prev.raw!r}, "
                    f"строка {idx} = {raw_value!r}. Однозначного значения нет -> отправляем 0",
                    barcode,
                    idx,
                    raw_value,
                    0,
                )
            )
        else:
            issues.append(
                Issue(
                    "DUPLICATE_SAME",
                    f"Дубль строки с тем же остатком {raw_value!r} (строка {prev.line_no}), схлопнут",
                    barcode,
                    idx,
                    raw_value,
                    amount,
                )
            )

    snap.rows_total = rows_total
    snap.rows_data = rows_data
    snap.header_skipped = header_skipped
    snap.items = items
    snap.issues = issues + snap.issues
    snap.empty = rows_data == 0 or not items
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


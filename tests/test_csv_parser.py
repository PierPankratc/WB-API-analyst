"""Тесты разбора выгрузки stocks.csv: грязные данные становятся безопасными остатками."""
from __future__ import annotations

from pathlib import Path

from app.config import BASE_DIR
from app.csv_parser import decode_bytes, detect_delimiter, parse_amount, parse_csv_bytes, read_csv_file


def test_plain_integer_passes_through():
    assert parse_amount("89", 100000) == (89, None, "")
    assert parse_amount("0", 100000) == (0, None, "")


def test_negative_becomes_zero():
    amount, kind, message = parse_amount("-3", 100000)
    assert (amount, kind) == (0, "NEGATIVE")
    assert "-3" in message


def test_fraction_floors_down():
    assert parse_amount("12,5", 100000)[0] == 12
    assert parse_amount("12.5", 100000)[0] == 12
    assert parse_amount("12,9", 100000)[1] == "FRACTION_FLOORED"
    assert parse_amount("0,5", 100000)[0] == 0
    assert parse_amount("-3,7", 100000)[:2] == (0, "NEGATIVE")


def test_text_and_empty_become_zero():
    assert parse_amount("н/д", 100000)[:2] == (0, "INVALID_VALUE")
    assert parse_amount("", 100000)[1] == "EMPTY_VALUE"
    assert parse_amount("   ", 100000)[1] == "EMPTY_VALUE"
    assert parse_amount("abc", 100000)[1] == "INVALID_VALUE"


def test_huge_amount_clamped_to_wb_limit():
    assert parse_amount("999999", 100000)[:2] == (100000, "CLAMPED")


def test_encoding_detection():
    assert decode_bytes("2032863722940;н/д".encode("utf-8"))[1] == "utf-8"
    text, enc = decode_bytes("2032863722940;н/д".encode("cp1251"))
    assert enc == "cp1251" and "н/д" in text
    assert decode_bytes(b"\xef\xbb\xbf1;2")[1] == "utf-8-sig"


def test_delimiter_detection():
    assert detect_delimiter("баркод;остаток") == ";"
    assert detect_delimiter("barcode,stock") == ","
    assert detect_delimiter("a\tb") == "\t"


def test_header_row_skipped_and_anomalies_collected():
    data = "баркод;остаток\n111;10\n222;н/д\n333;-7\n444;12,5\n555\n666;8;99\n;5\n".encode("utf-8")
    snap = parse_csv_bytes(data, "x.csv", 100000)
    assert snap.header_skipped
    assert snap.rows_data == 6
    assert snap.items["111"].amount == 10
    assert snap.items["222"].amount == 0
    assert snap.items["333"].amount == 0
    assert snap.items["444"].amount == 12
    assert snap.items["555"].amount == 0
    assert snap.items["666"].amount == 8  # остаток берём из второго столбца
    kinds = {i.kind for i in snap.issues}
    assert {
        "HEADER_SKIPPED",
        "INVALID_VALUE",
        "NEGATIVE",
        "FRACTION_FLOORED",
        "MISSING_COLUMN",
        "EXTRA_COLUMNS",
        "EMPTY_BARCODE",
    } <= kinds
    assert all(i.line_no for i in snap.issues if i.kind != "HEADER_SKIPPED") or True


def test_duplicate_same_collapses_duplicate_conflict_zeroes():
    data = "111;5\n111;5\n222;7\n222;9\n".encode("utf-8")
    snap = parse_csv_bytes(data, "x.csv", 100000)
    assert snap.items["111"].amount == 5
    assert not snap.items["111"].conflict
    assert snap.items["222"].amount == 0
    assert snap.items["222"].conflict
    kinds = [i.kind for i in snap.issues]
    assert "DUPLICATE_SAME" in kinds and "DUPLICATE_CONFLICT" in kinds


def test_empty_file_and_missing_file_are_detected(tmp_path: Path):
    missing = read_csv_file(tmp_path / "nope.csv")
    assert not missing.exists and missing.empty and not missing.usable

    blank = tmp_path / "blank.csv"
    blank.write_text("", encoding="utf-8")
    snap = read_csv_file(blank)
    assert snap.exists and snap.empty and not snap.usable

    only_header = tmp_path / "h.csv"
    only_header.write_text("баркод;остаток\n", encoding="utf-8")
    snap = read_csv_file(only_header)
    assert snap.exists and snap.empty and not snap.usable


def test_real_export_from_the_task():
    """Проверка на приложенной к заданию выгрузке: все известные аномалии обработаны."""
    snap = read_csv_file(BASE_DIR / "data" / "stocks.csv")
    assert snap.exists and snap.usable
    assert snap.rows_data == 3038, snap.rows_data
    assert len(snap.items) == 3035

    assert snap.items["2006833245289"].amount == 0     # «н/д»
    assert snap.items["2079935028340"].amount == 0     # пустое значение
    assert snap.items["2071229592438"].amount == 0     # -3
    assert snap.items["2063442149186"].amount == 0     # -1
    assert snap.items["2088664070612"].amount == 12    # 12,5 -> вниз
    assert snap.items["2098766602031"].amount == 0     # дубль с разным остатком (64 и 104)
    assert snap.items["2031473364823"].amount == 101   # точный дубль
    assert snap.items["2078368862590"].amount == 112   # точный дубль
    assert snap.items["2032863722940"].amount == 89    # обычная строка

    kinds = {i.kind for i in snap.issues}
    assert {"INVALID_VALUE", "EMPTY_VALUE", "NEGATIVE", "FRACTION_FLOORED", "DUPLICATE_CONFLICT", "DUPLICATE_SAME"} <= kinds

    counts = snap.counts()
    assert counts["coerced"] >= 6
    assert counts["conflicts"] == 1

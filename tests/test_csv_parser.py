"""Тесты разбора выгрузки stocks.csv: грязные данные становятся безопасными остатками."""
from __future__ import annotations

from pathlib import Path

from app.config import BASE_DIR
from app.csv_parser import (
    NO_WAREHOUSE,
    decode_bytes,
    detect_delimiter,
    detect_columns,
    parse_amount,
    parse_csv_bytes,
    read_csv_file,
)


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
    assert not snap.has_warehouse_column
    items = snap.items_for(NO_WAREHOUSE)
    assert items["111"].amount == 10
    assert items["222"].amount == 0
    assert items["333"].amount == 0
    assert items["444"].amount == 12
    assert items["555"].amount == 0
    assert items["666"].amount == 8  # остаток берём из второго столбца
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


def test_columns_are_found_by_header_not_by_position():
    """Порядок колонок произвольный: «остаток;склад;баркод» разбирается так же верно."""
    data = "остаток;склад;баркод\n10;Люберцы;111\n7;Основной;222\n".encode("utf-8")
    snap = parse_csv_bytes(data, "x.csv", 100000)
    assert snap.has_warehouse_column
    assert snap.columns == {"amount": 0, "warehouse": 1, "barcode": 2}
    assert snap.items_for("Люберцы")["111"].amount == 10
    assert snap.items_for("Основной")["222"].amount == 7


def test_warehouse_column_splits_the_same_barcode_between_warehouses():
    """Главный смысл колонки «склад»: один баркод на двух складах — это НЕ конфликт."""
    data = "баркод;склад;остаток\n111;Основной;40\n111;Люберцы;8\n".encode("utf-8")
    snap = parse_csv_bytes(data, "x.csv", 100000)
    assert snap.items_for("Основной")["111"].amount == 40
    assert snap.items_for("Люберцы")["111"].amount == 8
    assert not snap.items_for("Основной")["111"].conflict
    assert not any(i.kind == "DUPLICATE_CONFLICT" for i in snap.issues)
    assert snap.counts()["warehouses"] == {"Основной": 1, "Люберцы": 1}
    assert snap.positions == 2


def test_duplicate_conflict_is_per_warehouse():
    """Дубль с другим остатком обнуляет только свой склад, соседний склад не задевает."""
    data = "баркод;склад;остаток\n111;Основной;40\n111;Основной;41\n111;Люберцы;8\n".encode("utf-8")
    snap = parse_csv_bytes(data, "x.csv", 100000)
    assert snap.items_for("Основной")["111"].amount == 0
    assert snap.items_for("Основной")["111"].conflict
    assert snap.items_for("Люберцы")["111"].amount == 8
    conflict = [i for i in snap.issues if i.kind == "DUPLICATE_CONFLICT"]
    assert conflict and conflict[0].warehouse == "Основной"


def test_empty_warehouse_name_is_reported_and_kept_out_of_every_warehouse():
    data = "баркод;склад;остаток\n111;;40\n222;Основной;5\n".encode("utf-8")
    snap = parse_csv_bytes(data, "x.csv", 100000)
    assert [i.kind for i in snap.issues if i.kind == "WAREHOUSE_EMPTY"]
    assert snap.items_for("")["111"].amount == 40  # лежит в корзине «без названия»
    assert "111" not in snap.items_for("Основной")
    assert snap.warehouse_names == ["Основной"]


def test_scoped_issues_go_only_to_their_own_warehouse():
    data = "баркод;склад;остаток\n111;Основной;-3\n222;Люберцы;н/д\n".encode("utf-8")
    snap = parse_csv_bytes(data, "x.csv", 100000)
    main = {i.kind for i in snap.scoped_issues("Основной")}
    lubertsy = {i.kind for i in snap.scoped_issues("Люберцы")}
    assert "NEGATIVE" in main and "INVALID_VALUE" not in main
    assert "INVALID_VALUE" in lubertsy and "NEGATIVE" not in lubertsy
    assert "WAREHOUSE_COLUMN" in main and "WAREHOUSE_COLUMN" in lubertsy


def test_duplicate_same_collapses_duplicate_conflict_zeroes():
    data = "111;5\n111;5\n222;7\n222;9\n".encode("utf-8")
    snap = parse_csv_bytes(data, "x.csv", 100000)
    items = snap.items_for(NO_WAREHOUSE)
    assert items["111"].amount == 5
    assert not items["111"].conflict
    assert items["222"].amount == 0
    assert items["222"].conflict
    kinds = [i.kind for i in snap.issues]
    assert "DUPLICATE_SAME" in kinds and "DUPLICATE_CONFLICT" in kinds


def test_detect_columns_helper():
    assert detect_columns(["баркод", "склад", "остаток"]) == {"barcode": 0, "warehouse": 1, "amount": 2}
    assert detect_columns(["barcode", "qty"]) == {"barcode": 0, "amount": 1, "warehouse": None}
    assert detect_columns(["штрихкод", "warehouse", "free"]) == {"barcode": 0, "warehouse": 1, "amount": 2}
    # нет колонки остатка — позиционная схема, поведение как раньше
    assert detect_columns(["что-то", "непонятно"]) == {}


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
    """Текущая выгрузка заказчика (три колонки, два склада) + прежняя двухколоночная — обе годятся."""
    snap = read_csv_file(BASE_DIR / "data" / "stocks.csv")
    assert snap.exists and snap.usable
    assert snap.has_warehouse_column
    assert snap.rows_data == 3639, snap.rows_data
    assert snap.positions == 3636
    assert snap.counts()["warehouses"] == {"Основной": 3034, "Люберцы": 602}

    main = snap.items_for("Основной")
    lubertsy = snap.items_for("Люберцы")
    assert main["2006833245289"].amount == 0      # «н/д»
    assert main["2079935028340"].amount == 0      # пустое значение
    assert main["2071229592438"].amount == 0      # -3
    assert main["2063442149186"].amount == 0      # -1
    assert main["2088664070612"].amount == 12     # 12,5 -> вниз
    assert main["2098766602031"].amount == 0      # дубль с разным остатком (104 и 64)
    assert main["2031473364823"].amount == 101    # точный дубль
    assert main["2078368862590"].amount == 57     # точный дубль
    assert lubertsy["2046647192508"].amount == 0  # «н/д» на Люберцах
    assert main["2048022608529"].amount == 17     # обычная строка

    kinds = {i.kind for i in snap.issues}
    assert {
        "INVALID_VALUE", "EMPTY_VALUE", "NEGATIVE", "FRACTION_FLOORED",
        "DUPLICATE_CONFLICT", "DUPLICATE_SAME", "WAREHOUSE_COLUMN",
    } <= kinds

    counts = snap.counts()
    assert counts["coerced"] >= 7
    assert counts["conflicts"] == 1

    # Один баркод на обоих складах — две независимые позиции, не конфликт
    both = set(main) & set(lubertsy)
    assert len(both) == 600, len(both)
    assert not any(i.kind == "DUPLICATE_CONFLICT" and i.barcode in both for i in snap.issues)


def test_legacy_two_column_export_still_parses_the_old_way():
    """Прежняя выгрузка без колонки «склад» должна работать как раньше (обратная совместимость)."""
    snap = read_csv_file(BASE_DIR / "data" / "stocks_legacy_two_column.csv")
    assert snap.exists and snap.usable
    assert not snap.has_warehouse_column
    assert snap.rows_data == 3038
    assert snap.positions == 3035
    assert snap.warehouse_names == []
    items = snap.items_for(NO_WAREHOUSE)
    assert items["2032863722940"].amount == 89
    assert items["2098766602031"].amount == 0     # дубль с разным остатком
    assert items["2088664070612"].amount == 12    # 12,5 -> вниз

"""Тесты настроек: приоритет CLI > окружение > .env > дефолт и валидация."""
from __future__ import annotations

import pytest

from app.config import DEFAULTS, Settings, load_settings
from app.main import build_parser, prepare_settings


def test_defaults_are_used_when_nothing_else_set(tmp_path, monkeypatch):
    for name in DEFAULTS:
        monkeypatch.delenv(name, raising=False)
    settings = load_settings(env_file=tmp_path / "missing.env")
    assert settings.marketplace_api_url == DEFAULTS["WB_MARKETPLACE_API_URL"]
    assert settings.batch_size == 1000
    assert settings.max_retries == 3
    assert settings.warehouse_id is None
    assert settings.token == ""


def test_env_file_is_read_and_masked(tmp_path, monkeypatch):
    for name in DEFAULTS:
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / ".env"
    env.write_text(
        "WB_TOKEN=abcdefghijklmnopqrstuvwx\nWB_WAREHOUSE_ID=895977\nSYNC_INTERVAL_SECONDS=30\n"
        "CONFLICT_POLICY=min\n",
        encoding="utf-8",
    )
    settings = load_settings(env_file=env)
    assert settings.warehouse_id == 895977
    assert settings.sync_interval == 30
    assert settings.conflict_policy == "min"
    assert settings.masked_token == "abcdefgh…stuvwx (24 симв.)"
    assert "abcdefghijklmnopqrstuvwx" not in settings.public_dict()["token"]


def test_environment_beats_env_file(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("WB_BATCH_SIZE=500\n", encoding="utf-8")
    monkeypatch.setenv("WB_BATCH_SIZE", "250")
    settings = load_settings(env_file=env)
    assert settings.batch_size == 250
    assert settings.sources["WB_BATCH_SIZE"] == "env"


def test_cli_beats_environment_and_file(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("WB_BATCH_SIZE=500\nWB_WAREHOUSE_ID=111\n", encoding="utf-8")
    monkeypatch.setenv("WB_BATCH_SIZE", "250")
    settings = load_settings(cli={"batch_size": 100, "warehouse_id": 999}, env_file=env)
    assert settings.batch_size == 100 and settings.warehouse_id == 999
    assert settings.sources["WB_BATCH_SIZE"] == "cli"


def test_cli_flags_reach_settings(monkeypatch):
    """Регрессия: флаги --port/--csv/--interval/--batch-size/--retries должны применяться.

    Раньше mapping в prepare_settings использовал ключи не из dest argparse, и все флаги,
    кроме --warehouse-id, молча игнорировались.
    """
    for name in DEFAULTS:
        monkeypatch.delenv(name, raising=False)
    args = build_parser().parse_args(
        [
            "--port", "8123",
            "--host", "0.0.0.0",
            "--interval", "17",
            "--csv", "data/other.csv",
            "--warehouse-id", "424242",
            "--batch-size", "700",
            "--retries", "5",
            "--token", "ZZZZTOKEN",
            "--confirm-reset",
        ]
    )
    settings = prepare_settings(args)
    assert settings.web_port == 8123
    assert settings.web_host == "0.0.0.0"
    assert settings.sync_interval == 17.0
    assert settings.stocks_csv_path.name == "other.csv"
    assert settings.warehouse_id == 424242
    assert settings.batch_size == 700
    assert settings.max_retries == 5
    assert settings.token == "ZZZZTOKEN"
    assert settings.auto_confirm_reset is True


def test_validate_reports_fatal_configuration(tmp_path, monkeypatch):
    for name in DEFAULTS:
        monkeypatch.delenv(name, raising=False)
    settings = load_settings(env_file=tmp_path / "none.env")
    problems = settings.validate()
    assert any("WB_TOKEN" in p for p in problems)

    settings.batch_size = 5000
    settings.max_retries = -1
    settings.sync_interval = 0.5
    settings.reset_guard_ratio = 5
    settings.marketplace_api_url = "marketplace-api"
    settings.conflict_policy = "whatever"
    problems = settings.validate()
    assert len(problems) >= 6, problems


def test_paths_become_absolute(tmp_path, monkeypatch):
    for name in DEFAULTS:
        monkeypatch.delenv(name, raising=False)
    settings = load_settings(cli={"csv": "data/stocks.csv", "db": "x/y.db"}, env_file=tmp_path / "n.env")
    assert settings.stocks_csv_path.is_absolute()
    assert settings.db_path.is_absolute()

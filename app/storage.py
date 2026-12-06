"""Локальное состояние сервиса (SQLite).

Хранит то, что нужно переживать рестарт процесса:
  * историю проходов (для страницы мониторинга);
  * кэш каталога WB (баркод -> chrtId) с временем обновления;
  * снимок последних переданных остатков (для сверки дельты);
  * очередь обновлений, которые не прошли (добираются в следующих проходах);
  * подтверждения оператора (выбор склада, разрешение на обнуление всего склада).
Одна база, один процесс: sqlite3 открыт с check_same_thread=False и защищён RLock.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from .csv_parser import Issue

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS catalog (
    chrt_id     INTEGER PRIMARY KEY,
    nm_id       INTEGER,
    skus        TEXT NOT NULL,
    vendor_code TEXT,
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at   TEXT NOT NULL,
    finished_at  TEXT,
    trigger      TEXT,
    mode         TEXT,
    status       TEXT,
    message      TEXT,
    file_exists  INTEGER,
    file_empty   INTEGER,
    file_size    INTEGER,
    file_sha     TEXT,
    rows_total   INTEGER,
    rows_data    INTEGER,
    csv_items    INTEGER,
    chrt_known   INTEGER,
    planned      INTEGER,
    sent         INTEGER,
    updated      INTEGER,
    unchanged    INTEGER,
    failed       INTEGER,
    duration_ms  INTEGER,
    issues       TEXT,
    errors       TEXT
);
CREATE TABLE IF NOT EXISTS pending (
    chrt_id     INTEGER PRIMARY KEY,
    sku         TEXT,
    amount      INTEGER,
    attempts    INTEGER DEFAULT 0,
    last_status INTEGER,
    last_error  TEXT,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_started ON runs (started_at DESC);
"""

MAX_STORED_LIST = 400


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds")


class Store:
    """Тонкий потокобезопасный слой над sqlite3."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    # --- низкоуровневые помощники ---
    def _rows(self, sql: str, params: tuple = ()) -> list[dict]:
        with self._lock:
            cur = self._conn.execute(sql, params)
            out = [dict(r) for r in cur.fetchall()]
            cur.close()
            return out

    def _one(self, sql: str, params: tuple = ()) -> dict | None:
        rows = self._rows(sql, params)
        return rows[0] if rows else None

    def _run(self, sql: str, params: tuple = ()) -> int:
        with self._lock:
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            rid = cur.lastrowid
            n = cur.rowcount
            cur.close()
            return rid if rid else n

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # --- ключ/значение и подтверждения оператора ---
    def kv_get(self, key: str, default=None):
        row = self._one("SELECT value FROM kv WHERE key = ?", (key,))
        if row is None:
            return default
        try:
            return json.loads(row["value"])
        except json.JSONDecodeError:
            return row["value"]

    def kv_set(self, key: str, value) -> None:
        self._run(
            "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, json.dumps(value, ensure_ascii=False, default=str), now_iso()),
        )

    def kv_delete(self, key: str) -> None:
        self._run("DELETE FROM kv WHERE key = ?", (key,))

    # --- кэш каталога ---
    def replace_catalog(self, rows: list[dict]) -> int:
        ts = now_iso()
        with self._lock:
            self._conn.execute("DELETE FROM catalog")
            self._conn.executemany(
                "INSERT OR REPLACE INTO catalog (chrt_id, nm_id, skus, vendor_code, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                [
                    (
                        int(r["chrt_id"]),
                        r.get("nm_id"),
                        json.dumps(r.get("skus") or [], ensure_ascii=False),
                        r.get("vendor_code") or "",
                        ts,
                    )
                    for r in rows
                ],
            )
            self._conn.commit()
        self.kv_set("catalog_fetched_at", ts)
        return len(rows)

    def load_catalog(self) -> list[dict]:
        out: list[dict] = []
        for row in self._rows("SELECT chrt_id, nm_id, skus, vendor_code, updated_at FROM catalog"):
            try:
                skus = json.loads(row["skus"])
            except json.JSONDecodeError:
                skus = []
            out.append(
                {
                    "chrt_id": row["chrt_id"],
                    "nm_id": row["nm_id"],
                    "skus": skus,
                    "vendor_code": row["vendor_code"],
                    "updated_at": row["updated_at"],
                }
            )
        return out

    def catalog_info(self) -> dict:
        row = self._one("SELECT COUNT(*) AS n FROM catalog")
        return {"count": (row or {}).get("n", 0), "fetched_at": self.kv_get("catalog_fetched_at")}


    # --- история проходов ---
    def start_run(self, trigger: str, mode: str = "") -> int:
        return self._run(
            "INSERT INTO runs (started_at, trigger, mode, status, message) VALUES (?, ?, ?, ?, ?)",
            (now_iso(), trigger, mode, "running", ""),
        )

    def finish_run(self, run_id: int, *, status: str, message: str = "", **fields) -> None:
        cols = {
            "finished_at": now_iso(),
            "status": status,
            "message": message,
            **{k: v for k, v in fields.items() if v is not None},
        }
        sets = ", ".join(f"{k} = ?" for k in cols)
        self._run(f"UPDATE runs SET {sets} WHERE id = ?", tuple(cols.values()) + (run_id,))

    def latest_run(self) -> dict | None:
        return self._one("SELECT * FROM runs ORDER BY id DESC LIMIT 1")

    def runs(self, limit: int = 20) -> list[dict]:
        return self._rows("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (int(limit),))

    def run_counters(self) -> dict:
        row = self._one(
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS ok, "
            "SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END) AS errored, "
            "SUM(CASE WHEN status LIKE 'awaiting%' THEN 1 ELSE 0 END) AS waiting "
            "FROM runs"
        ) or {}
        return {k: (v or 0) for k, v in row.items()}

    # --- очередь непроведённых обновлений ---
    def pending_all(self) -> list[dict]:
        return self._rows("SELECT * FROM pending ORDER BY attempts DESC, chrt_id")

    def pending_count(self) -> int:
        row = self._one("SELECT COUNT(*) AS n FROM pending")
        return (row or {}).get("n", 0)

    def pending_mark_failed(self, rows: list[dict]) -> None:
        ts = now_iso()
        with self._lock:
            self._conn.executemany(
                "INSERT INTO pending (chrt_id, sku, amount, attempts, last_status, last_error, updated_at) "
                "VALUES (?, ?, ?, 1, ?, ?, ?) "
                "ON CONFLICT(chrt_id) DO UPDATE SET sku = excluded.sku, amount = excluded.amount, "
                "attempts = attempts + 1, last_status = excluded.last_status, "
                "last_error = excluded.last_error, updated_at = excluded.updated_at",
                [
                    (
                        int(r["chrt_id"]),
                        r.get("sku") or "",
                        int(r.get("amount") or 0),
                        r.get("status"),
                        str(r.get("error") or "")[:500],
                        ts,
                    )
                    for r in rows
                ],
            )
            self._conn.commit()

    def pending_clear(self, chrt_ids: list[int]) -> None:
        ids = [int(i) for i in chrt_ids if i is not None]
        if not ids:
            return
        with self._lock:
            self._conn.executemany("DELETE FROM pending WHERE chrt_id = ?", [(i,) for i in ids])
            self._conn.commit()

    def pending_settle(self, ok_ids: list[int], failed: list[dict]) -> None:
        """Обновляет очередь одним транзакционным шагом: успешные убираем, непроведённые копим."""
        with self._lock:
            self.pending_clear(ok_ids)
            self.pending_mark_failed(failed)

    # --- снимок переданных остатков (chrtId -> amount) ---
    def save_snapshot(self, amounts: dict[int, int]) -> None:
        self.kv_set("last_applied", {str(k): v for k, v in amounts.items()})

    def load_snapshot(self) -> dict[int, int]:
        raw = self.kv_get("last_applied", {}) or {}
        out: dict[int, int] = {}
        for k, v in raw.items():
            try:
                out[int(k)] = int(v)
            except (TypeError, ValueError):
                continue
        return out

    # --- сводка для мониторинга ---
    def stats(self) -> dict:
        cat = self.catalog_info()
        snap = self.load_snapshot()
        return {
            "catalog_count": cat["count"],
            "catalog_fetched_at": cat["fetched_at"],
            "snapshot_count": len(snap),
            "pending": self.pending_count(),
            "runs": self.run_counters(),
            "db_path": str(self.path),
        }


def dump_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def trim_issues(items: list[dict] | list, limit: int = MAX_STORED_LIST) -> tuple[str, bool]:
    """Сериализует проблемы в JSON с ограничением размера (чтобы БД не раздувалась)."""
    arr = [i.as_dict() if isinstance(i, Issue) else dict(i) for i in items]  # noqa: F821
    truncated = len(arr) > limit
    if truncated:
        arr = arr[:limit]
    return dump_json(arr), truncated


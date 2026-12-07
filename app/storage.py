"""Локальное состояние сервиса (SQLite).

Хранит то, что нужно переживать рестарт процесса:
  * историю проходов (для страницы мониторинга);
  * кэш каталога WB (баркод -> chrtId) с временем обновления;
  * снимок последних переданных остатков (для сверки дельты) — с ключом (склад, chrtId),
    потому что один и тот же chrtId на двух складах имеет разные остатки;
  * очередь обновлений, которые не прошли (добираются в следующих проходах) — тоже по складам;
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
    need_kiz    INTEGER NOT NULL DEFAULT 0,
    kiz_marked  INTEGER NOT NULL DEFAULT 0,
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
    warehouse_id INTEGER NOT NULL DEFAULT 0,
    chrt_id     INTEGER NOT NULL,
    sku         TEXT,
    amount      INTEGER,
    attempts    INTEGER DEFAULT 0,
    last_status INTEGER,
    last_error  TEXT,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (warehouse_id, chrt_id)
);
CREATE INDEX IF NOT EXISTS idx_runs_started ON runs (started_at DESC);
CREATE INDEX IF NOT EXISTS idx_pending_wh ON pending (warehouse_id);
"""

# Прежнее определение очереди (один склад, chrtId как единственный ключ). Нужно для
# распознавания старой базы при миграции: без склада в ключении позиции двух складов
# затирала бы друг друга.
PENDING_LEGACY_MARK = "chrt_id     INTEGER PRIMARY KEY"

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
        self._migrate_pending()
        self._migrate_catalog()

    def _migrate_catalog(self) -> None:
        """Достраивает признаки маркировки в кэше карточек (база могла быть создана раньше).

        Content API отдаёт needKiz/kizMarked по каждой карточке: это второй, независимый от
        настройки источник истины о том, что товар стал маркированным.
        """
        cols = {r["name"] for r in self._rows("PRAGMA table_info(catalog)")}
        with self._lock:
            for name in ("need_kiz", "kiz_marked"):
                if name not in cols:
                    self._conn.execute(f"ALTER TABLE catalog ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0")
            self._conn.commit()

    def _migrate_pending(self) -> None:
        """Достраивает измерение склада в очереди повторов (база могла быть создана раньше).

        Старые записи получают склад, подтверждённый оператором (или настроенный), чтобы
        перенесённое в очередь повторилось на том же складе, а не попало в безымянный нуль.
        """
        row = self._one("SELECT sql FROM sqlite_master WHERE type='table' AND name='pending'")
        sql = " ".join(((row or {}).get("sql") or "").split())
        if not sql or "PRIMARY KEY (warehouse_id, chrt_id)" in sql:
            return
        confirmed = self.kv_get("warehouse_confirmed") or {}
        legacy_wh = int(confirmed.get("id") or 0)
        with self._lock:
            self._conn.executescript(
                """
                ALTER TABLE pending RENAME TO pending_legacy;
                CREATE TABLE pending (
                    warehouse_id INTEGER NOT NULL DEFAULT 0,
                    chrt_id     INTEGER NOT NULL,
                    sku         TEXT,
                    amount      INTEGER,
                    attempts    INTEGER DEFAULT 0,
                    last_status INTEGER,
                    last_error  TEXT,
                    updated_at  TEXT NOT NULL,
                    PRIMARY KEY (warehouse_id, chrt_id)
                );
                CREATE INDEX IF NOT EXISTS idx_pending_wh ON pending (warehouse_id);
                """
            )
            self._conn.execute(
                "INSERT OR REPLACE INTO pending (warehouse_id, chrt_id, sku, amount, attempts, "
                "last_status, last_error, updated_at) "
                "SELECT ?, chrt_id, sku, amount, attempts, last_status, last_error, updated_at FROM pending_legacy",
                (legacy_wh,),
            )
            self._conn.execute("DROP TABLE pending_legacy")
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
                "INSERT OR REPLACE INTO catalog (chrt_id, nm_id, skus, vendor_code, need_kiz, kiz_marked, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        int(r["chrt_id"]),
                        r.get("nm_id"),
                        json.dumps(r.get("skus") or [], ensure_ascii=False),
                        r.get("vendor_code") or "",
                        1 if r.get("need_kiz") else 0,
                        1 if r.get("kiz_marked") else 0,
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
        for row in self._rows(
            "SELECT chrt_id, nm_id, skus, vendor_code, need_kiz, kiz_marked, updated_at FROM catalog"
        ):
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
                    "need_kiz": bool(row["need_kiz"]),
                    "kiz_marked": bool(row["kiz_marked"]),
                    "updated_at": row["updated_at"],
                }
            )
        return out

    def catalog_marked(self) -> int:
        """Сколько размеров карточки WB считают маркированными (needKiz или kizMarked)."""
        row = self._one("SELECT COUNT(*) AS n FROM catalog WHERE need_kiz = 1 OR kiz_marked = 1")
        return (row or {}).get("n", 0)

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

    # --- очередь непроведённых обновлений (ключ: склад + chrtId) ---
    def pending_all(self, warehouse_id: int | None = None) -> list[dict]:
        if warehouse_id is None:
            return self._rows("SELECT * FROM pending ORDER BY attempts DESC, warehouse_id, chrt_id")
        return self._rows(
            "SELECT * FROM pending WHERE warehouse_id = ? ORDER BY attempts DESC, chrt_id", (int(warehouse_id),)
        )

    def pending_count(self, warehouse_id: int | None = None) -> int:
        if warehouse_id is None:
            row = self._one("SELECT COUNT(*) AS n FROM pending")
        else:
            row = self._one("SELECT COUNT(*) AS n FROM pending WHERE warehouse_id = ?", (int(warehouse_id),))
        return (row or {}).get("n", 0)

    def pending_mark_failed(self, rows: list[dict]) -> None:
        ts = now_iso()
        with self._lock:
            self._conn.executemany(
                "INSERT INTO pending (warehouse_id, chrt_id, sku, amount, attempts, last_status, last_error, updated_at) "
                "VALUES (?, ?, ?, ?, 1, ?, ?, ?) "
                "ON CONFLICT(warehouse_id, chrt_id) DO UPDATE SET sku = excluded.sku, amount = excluded.amount, "
                "attempts = attempts + 1, last_status = excluded.last_status, "
                "last_error = excluded.last_error, updated_at = excluded.updated_at",
                [
                    (
                        int(r.get("warehouse_id") or 0),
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

    def pending_clear(self, warehouse_id: int, chrt_ids: list[int]) -> None:
        ids = [int(i) for i in chrt_ids if i is not None]
        if not ids:
            return
        with self._lock:
            self._conn.executemany(
                "DELETE FROM pending WHERE warehouse_id = ? AND chrt_id = ?",
                [(int(warehouse_id), i) for i in ids],
            )
            self._conn.commit()

    def pending_settle(self, warehouse_id: int, ok_ids: list[int], failed: list[dict]) -> None:
        """Обновляет очередь склада одним транзакционным шагом: успешные убираем, непроведённые копим."""
        with self._lock:
            self.pending_clear(warehouse_id, ok_ids)
            for row in failed:
                row.setdefault("warehouse_id", int(warehouse_id))
            self.pending_mark_failed(failed)

    # --- снимок переданных остатков ((склад, chrtId) -> amount) ---
    def save_snapshot(self, amounts: dict[tuple[int, int], int]) -> None:
        self.kv_set("last_applied", {f"{int(wh)}:{int(cid)}": v for (wh, cid), v in amounts.items()})

    def load_snapshot(self) -> dict[tuple[int, int], int]:
        """Снимок по ключу (warehouseId, chrtId).

        Записи старого формата (только chrtId, без склада) получают warehouseId=0: они не
        совпадут ни с каким реальным складом, и позиция будет отправлена заново. Это
        безопаснее, чем принять старый чужой ноль за актуальный остаток.
        """
        raw = self.kv_get("last_applied", {}) or {}
        out: dict[tuple[int, int], int] = {}
        for k, v in raw.items():
            try:
                key = str(k)
                if ":" in key:
                    wh, _, cid = key.partition(":")
                    out[(int(wh), int(cid))] = int(v)
                else:
                    out[(0, int(key))] = int(v)
            except (TypeError, ValueError):
                continue
        return out

    def snapshot_for(self, warehouse_id: int) -> dict[int, int]:
        wh = int(warehouse_id)
        return {cid: amt for (w, cid), amt in self.load_snapshot().items() if w == wh}

    # --- покрытие выгрузки и подтвержденные склады (по каждому складу отдельно) ---
    def load_covered(self) -> dict[int, int]:
        """Сколько размеров покрывала выгрузка в прошлом проходе — по складам."""
        raw = self.kv_get("last_covered", {}) or {}
        if isinstance(raw, (int, float, str)):
            return {}  # старый формат (одно число): сравнивать не с чем, охрана молчит
        out: dict[int, int] = {}
        for k, v in raw.items():
            try:
                out[int(k)] = int(v)
            except (TypeError, ValueError):
                continue
        return out

    def save_covered(self, warehouse_id: int, covered: int) -> None:
        data = self.load_covered()
        data[int(warehouse_id)] = int(covered)
        self.kv_set("last_covered", {str(k): v for k, v in data.items()})

    def confirmed_warehouses(self) -> dict[int, dict]:
        """Склады, подтверждённые оператором (или выбранные автоматически), по id."""
        raw = self.kv_get("warehouses_confirmed") or {}
        out: dict[int, dict] = {}
        for k, v in raw.items():
            try:
                out[int(k)] = dict(v)
            except (TypeError, ValueError):
                continue
        legacy = self.kv_get("warehouse_confirmed")
        if legacy and legacy.get("id") and int(legacy["id"]) not in out:
            out[int(legacy["id"])] = dict(legacy)
        return out

    def confirm_warehouse(self, warehouse_id: int, name: str = "", by: str = "ui") -> None:
        wid = int(warehouse_id)
        record = {"id": wid, "name": name, "by": by, "at": now_iso()}
        data = self.confirmed_warehouses()
        data[wid] = record
        self.kv_set("warehouses_confirmed", {str(k): v for k, v in data.items()})
        # Дублируем в старый ключ: страница мониторинга и внешние скрипты читают его.
        self.kv_set("warehouse_confirmed", record)

    # --- привязки «имя склада в выгрузке -> warehouseId» (подтверждаются оператором) ---
    def warehouse_links(self) -> dict[str, int]:
        raw = self.kv_get("warehouse_links") or {}
        out: dict[str, int] = {}
        for k, v in raw.items():
            try:
                out[str(k)] = int(v)
            except (TypeError, ValueError):
                continue
        return out

    def link_warehouse(self, export_name_key: str, warehouse_id: int) -> None:
        """Запоминает привязку «имя склада из выгрузки -> warehouseId» (ключ уже нормализован)."""
        data = self.warehouse_links()
        data[str(export_name_key)] = int(warehouse_id)
        self.kv_set("warehouse_links", data)

    # --- сводка для мониторинга ---
    def stats(self) -> dict:
        cat = self.catalog_info()
        snap = self.load_snapshot()
        by_wh_snap: dict[str, int] = {}
        for wh, _cid in snap:
            by_wh_snap[str(wh)] = by_wh_snap.get(str(wh), 0) + 1
        by_wh_pending = {
            str(r["warehouse_id"]): r["n"]
            for r in self._rows("SELECT warehouse_id, COUNT(*) AS n FROM pending GROUP BY warehouse_id")
        }
        return {
            "catalog_count": cat["count"],
            "catalog_fetched_at": cat["fetched_at"],
            "snapshot_count": len(snap),
            "snapshot_by_warehouse": by_wh_snap,
            "pending": self.pending_count(),
            "pending_by_warehouse": by_wh_pending,
            "covered_by_warehouse": self.load_covered(),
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


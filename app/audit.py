"""Логирование.

Два независимых потока записей:
  * logs/service.log  - человекочитаемый лог работы сервиса (ротация);
  * logs/wb_http.jsonl - ПОЛНЫЙ аудит каждого запроса и ответа WB API целиком (ротация),
    заголовок Authorization всегда замаскирован, чтобы токен не утекал в логи и в архив.
"""
from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

REDACT = {"authorization", "cookie", "proxy-authorization", "x-authorization"}
BODY_LIMIT = 20000


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds")


def mask_header(name: str, value: str) -> str:
    if name.lower() in REDACT:
        v = str(value)
        tail = v[-6:] if len(v) > 12 else ""
        return f"***masked({len(v)} chars, …{tail})" if tail else "***masked"
    return str(value)


def scrub_headers(headers) -> dict[str, str]:
    return {k: mask_header(k, v) for k, v in dict(headers).items()}


def truncate(text: str, limit: int = BODY_LIMIT) -> str:
    if text is None:
        return ""
    text = str(text)
    if len(text) <= limit:
        return text
    return text[:limit] + f"…[обрезано, всего {len(text)} символов]"


def _handler(cls, path: Path, max_bytes: int, backups: int, formatter: logging.Formatter):
    path.parent.mkdir(parents=True, exist_ok=True)
    h = cls(str(path), maxBytes=max_bytes, backupCount=backups, encoding="utf-8")
    h.setFormatter(formatter)
    h.setLevel(logging.DEBUG)
    return h


def setup_logging(log_dir: Path, max_bytes: int, backups: int, level: int = logging.INFO) -> logging.Logger:
    """Настраивает root-логгер: консоль + файл с ротацией. Идемпотентно."""
    logger = logging.getLogger("wbstocks")
    if getattr(logger, "_configured", False):
        return logger
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s | %(message)s", "%Y-%m-%d %H:%M:%S")
    logger.addHandler(_handler(RotatingFileHandler, Path(log_dir) / "service.log", max_bytes, backups, fmt))
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    console.setLevel(level)
    logger.addHandler(console)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logger._configured = True  # type: ignore[attr-defined]
    return logger


class HttpAudit:
    """Пишет каждый HTTP обмен с WB целиком (запрос + ответ) в JSONL с ротацией."""

    def __init__(self, log_dir: Path, max_bytes: int, backups: int, bodies: bool = True):
        self.path = Path(log_dir) / "wb_http.jsonl"
        self.bodies = bodies
        self.logger = logging.getLogger("wbstocks.audit")
        self.logger.setLevel(logging.DEBUG)
        self.logger.propagate = False
        self.logger.handlers.clear()
        self.logger.addHandler(
            _handler(RotatingFileHandler, self.path, max_bytes, backups, logging.Formatter("%(message)s"))
        )
        self.count = 0

    def write(self, entry: dict) -> None:
        entry.setdefault("ts", now_iso())
        self.logger.info(json.dumps(entry, ensure_ascii=False, default=str))
        self.count += 1

    def request(
        self,
        *,
        op: str,
        method: str,
        url: str,
        headers: dict,
        payload,
        attempt: int,
        attempts_total: int,
    ) -> None:
        rec = {
            "kind": "request",
            "op": op,
            "method": method,
            "url": url,
            "headers": scrub_headers(headers),
            "attempt": attempt,
            "attempts_total": attempts_total,
        }
        if self.bodies:
            rec["body"] = payload
        self.write(rec)

    def response(
        self,
        *,
        op: str,
        method: str,
        url: str,
        status: int,
        headers: dict,
        body: str,
        elapsed_ms: float,
        attempt: int,
        attempts_total: int,
        error=None,
    ) -> None:
        rec = {
            "kind": "response",
            "op": op,
            "method": method,
            "url": url,
            "status": status,
            "headers": scrub_headers(headers),
            "elapsed_ms": elapsed_ms,
            "attempt": attempt,
            "attempts_total": attempts_total,
        }
        if self.bodies:
            rec["body"] = truncate(body)
        if error is not None:
            rec["exception"] = str(error)
        self.write(rec)

    def tail(self, limit: int = 40) -> list[dict]:
        """Последние N записей аудита (для страницы мониторинга)."""
        if not self.path.is_file():
            return []
        try:
            data = self.path.read_bytes()
        except OSError:
            return []
        lines = [ln for ln in data.decode("utf-8", "replace").splitlines() if ln.strip()]
        out: list[dict] = []
        for ln in reversed(lines[-limit * 4:]):
            try:
                obj = json.loads(ln)
            except json.JSONDecodeError:
                continue
            out.append(obj)
            if len(out) >= limit:
                break
        return list(reversed(out))

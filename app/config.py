"""Настройки сервиса.

Приоритет значений: аргументы CLI -> переменные окружения -> файл .env -> значения по умолчанию.
Ни один адрес API, путь или токен в коде не захардкожен (см. .env.example), поэтому сервис
можно перевести с учебного стенда на боевой одной настройкой.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_ENV_FILE = BASE_DIR / ".env"

DEFAULTS: dict[str, str] = {
    "WB_TOKEN": "",
    "WB_CONTENT_API_URL": "https://content-api.essentq.ru",
    "WB_MARKETPLACE_API_URL": "https://marketplace-api.essentq.ru",
    "WB_COMMON_API_URL": "https://common-api.essentq.ru",
    "WB_WAREHOUSE_ID": "",
    "WAREHOUSE_MAP": "",
    "STOCKS_CSV_PATH": "data/stocks.csv",
    "FILE_STABILITY_DELAY": "1.5",
    "SYNC_INTERVAL_SECONDS": "60",
    "WB_BATCH_SIZE": "1000",
    "WB_MAX_RETRIES": "3",
    "WB_MAX_AMOUNT": "100000",
    "CATALOG_TTL_SECONDS": "3600",
    "WB_ISOLATE_ERRORS": "true",
    "CONFLICT_POLICY": "zero",
    # --- Маркированные товары (Честный знак) ---
    # Список артикулов (vendorCode) WB, которые стали маркированными: на каждую единицу
    # задания поставки нужен отдельный код маркировки. Пусто = маркировки нет ни у чего.
    "MARKED_VENDOR_CODES": "",
    # Файл выгруженных из Честного знака кодов маркировки (по одному коду в строке)
    "MARKING_CODES_PATH": "data/marking_codes.txt",
    # Создавать ли поставку в WB. false = только план и лист ожидания (ничего не пишем),
    # true = реально создать поставку, заложить товары и передать коды маркировки.
    "SUPPLY_CREATE": "false",
    "RESET_GUARD_RATIO": "0.5",
    "REQUIRE_CONFIRMATION": "true",
    "AUTO_CONFIRM_RESET": "true",
    "WB_MAX_REQUESTS_PER_PASS": "300",
    "WB_HTTP_TIMEOUT": "30",
    "WB_CONNECT_TIMEOUT": "10",
    "WB_MARKETPLACE_RPS": "1.5",
    "WB_CONTENT_RPS": "0.8",
    "WB_BACKOFF_BASE": "1.0",
    "WB_BACKOFF_CAP": "20.0",
    "WB_RATE_COOLDOWN": "1.0",
    "DB_PATH": "data/wb_stocks.db",
    "LOG_DIR": "logs",
    "LOG_MAX_BYTES": "20971520",
    "LOG_BACKUP_COUNT": "5",
    "LOG_BODIES": "true",
    "WEB_HOST": "127.0.0.1",
    "WEB_PORT": "8000",
}


# Канонические имена CLI: env-переменная -> имя параметра у argparse (dest).
# Один словарь на весь проект: именно поэтому --port/--csv/--interval не могут «молча»
# перестать применяться (раньше mapping жил в main.py и разъезжался с load_settings).
CLI_KEYS: dict[str, str] = {
    "WB_TOKEN": "token",
    "WB_CONTENT_API_URL": "content_api_url",
    "WB_MARKETPLACE_API_URL": "marketplace_api_url",
    "WB_COMMON_API_URL": "common_api_url",
    "WB_WAREHOUSE_ID": "warehouse_id",
    "WAREHOUSE_MAP": "warehouse_map",
    "STOCKS_CSV_PATH": "csv",
    "FILE_STABILITY_DELAY": "file_stability_delay",
    "SYNC_INTERVAL_SECONDS": "interval",
    "WB_BATCH_SIZE": "batch_size",
    "WB_MAX_RETRIES": "retries",
    "WB_MAX_AMOUNT": "max_amount",
    "CATALOG_TTL_SECONDS": "catalog_ttl",
    "WB_ISOLATE_ERRORS": "isolate_errors",
    "CONFLICT_POLICY": "conflict_policy",
    "MARKED_VENDOR_CODES": "marked_codes",
    "MARKING_CODES_PATH": "marking_codes",
    "SUPPLY_CREATE": "create_supply",
    "RESET_GUARD_RATIO": "reset_guard_ratio",
    "REQUIRE_CONFIRMATION": "require_confirmation",
    "AUTO_CONFIRM_RESET": "confirm_reset",
    "WB_HTTP_TIMEOUT": "http_timeout",
    "WB_CONNECT_TIMEOUT": "connect_timeout",
    "WB_MARKETPLACE_RPS": "marketplace_rps",
    "WB_CONTENT_RPS": "content_rps",
    "WB_BACKOFF_BASE": "backoff_base",
    "WB_BACKOFF_CAP": "backoff_cap",
    "WB_RATE_COOLDOWN": "rate_cooldown",
    "DB_PATH": "db",
    "LOG_DIR": "log_dir",
    "LOG_MAX_BYTES": "log_max_bytes",
    "LOG_BACKUP_COUNT": "log_backup_count",
    "LOG_BODIES": "log_bodies",
    "WEB_HOST": "host",
    "WEB_PORT": "port",
}


def _read_env_file(path: Path) -> dict[str, str]:
    """Читает .env (через python-dotenv, при его отсутствии - простым парсером)."""
    out: dict[str, str] = {}
    if not path or not Path(path).is_file():
        return out
    raw: dict = {}
    try:
        from dotenv import dotenv_values

        raw = dict(dotenv_values(path))
    except Exception:  # pragma: no cover - fallback без python-dotenv
        for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            raw[k.strip()] = v.strip().strip("\"'")
    for k, v in raw.items():
        if k and v is not None:
            out[str(k).strip().upper()] = str(v).strip()
    return out


def _to_bool(value, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on", "y", "да"}


def _to_int(value, default: int) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _to_float(value, default: float) -> float:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


def _abs_path(value, base: Path = BASE_DIR) -> Path:
    p = Path(str(value).strip() or ".")
    return p if p.is_absolute() else (base / p)


def normalize_warehouse_name(name) -> str:
    """Ключ сопоставления склада: «Склад Люберцы» и «Люберцы» -> «люберцы».

    Одно и то же место хранения складская программа и кабинет WB называют по-разному
    («Основной» в выгрузке, «Основной склад» в кабинете), поэтому сравниваем имена по
    значимым словам: регистр, «ё»/«е», пунктуация и служебные слова отброшены.
    """
    s = str(name or "").casefold().replace("ё", "е")
    s = re.sub(r"[^\w\s]", " ", s, flags=re.UNICODE)
    stop = {"склад", "warehouse", "fbs", "офис", "office", "собственный", "свой", "мл", "№"}
    return " ".join(t for t in s.split() if t and t not in stop)


def split_list(value) -> list[str]:
    """Настройки-списки: «TS-0011,TS-0368» -> ['TS-0011', 'TS-0368'] (пустые отброшены)."""
    return [p.strip() for p in re.split(r"[,;|]", str(value or "")) if p.strip()]


def parse_warehouse_map(value) -> dict[str, int]:
    """«Основной=895977;Люберцы=780531» -> {'основной': 895977, 'люберцы': 780531}.

    Ключи нормализуются тем же алгоритмом, что и имена складов WB, поэтому в настройке
    можно писать и короткое имя из выгрузки, и полное имя из кабинета.
    """
    out: dict[str, int] = {}
    for part in re.split(r"[;,\n]", str(value or "")):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, _, wid = part.partition("=")
        try:
            wid_i = int(wid.strip())
        except ValueError:
            continue
        key = normalize_warehouse_name(name)
        if key:
            out[key] = wid_i
    return out


@dataclass
class Settings:
    """Все настройки сервиса одним объектом."""

    # --- Wildberries API ---
    token: str = ""
    content_api_url: str = DEFAULTS["WB_CONTENT_API_URL"]
    marketplace_api_url: str = DEFAULTS["WB_MARKETPLACE_API_URL"]
    common_api_url: str = DEFAULTS["WB_COMMON_API_URL"]
    warehouse_id: int | None = None
    # Сопоставление «имя склада в выгрузке -> warehouseId в кабинете WB». Нужен, потому что
    # складская программа называет склады короче кабинета («Люберцы» vs «Склад Люберцы»).
    warehouse_map: dict[str, int] = field(default_factory=dict)
    warehouse_map_raw: str = ""

    # --- Файл обмена ---
    stocks_csv_path: Path = BASE_DIR / "data" / "stocks.csv"
    file_stability_delay: float = 1.5

    # --- Синхронизация ---
    sync_interval: float = 60.0
    batch_size: int = 1000
    max_retries: int = 3
    max_amount: int = 100000
    catalog_ttl: float = 3600.0
    isolate_errors: bool = True
    reset_guard_ratio: float = 0.5
    require_confirmation: bool = True
    # По ТЗ пункт 5 категоричен: нет файла / пустой файл -> обнулить остатки. По умолчанию
    # обнуление выполняется СРАЗУ, без остановки. REQUIRE_CONFIRMATION при этом остаётся
    # включённым и охраняет другой случай — выбор склада, когда их в кабинете несколько.
    # AUTO_CONFIRM_RESET=false возвращает «спрашивать перед обнулением склада» (см. README §4).
    auto_confirm_reset: bool = True
    # Потолок HTTP-запросов к WB за один проход. Лимит метода остатков ~300 запросов в минуту,
    # поэтому при нештатном массовом отказе проход обязан остановиться на этом пороге и
    # перенести остальное в очередь повторов, а не долбить API тысячу раз.
    max_requests_per_pass: int = 300
    # Что делать, когда один размер (chrtId) закрыт несколькими баркодами с разными остатками:
    #   zero - отправлять 0 (консервативно, не продадим лишнего);
    #   min  - брать меньший остаток;
    #   max  - брать больший (рискованно: возможен оверселл).
    conflict_policy: str = "zero"

    # --- Маркированные товары (Честный знак) ---
    # Артикулы (vendorCode), у которых появилась маркировка: без кода маркировки на каждую
    # единицу задания поставки не уедут. Пустой список = маркировки нет ни у одного товара.
    marked_vendor_codes: list[str] = field(default_factory=list)
    marking_codes_path: Path = BASE_DIR / "data" / "marking_codes.txt"
    # false (по умолчанию) = поставку в WB не создаём, только план и лист ожидания.
    # Включается осознанно: SUPPLY_CREATE=true или флаг --create-supply.
    supply_create: bool = False

    # --- HTTP и лимиты ---
    http_timeout: float = 30.0
    connect_timeout: float = 10.0
    marketplace_rps: float = 1.5
    content_rps: float = 0.8
    backoff_base: float = 1.0
    backoff_cap: float = 20.0
    rate_cooldown: float = 1.0

    # --- Хранилище и логи ---
    db_path: Path = BASE_DIR / "data" / "wb_stocks.db"
    log_dir: Path = BASE_DIR / "logs"
    log_max_bytes: int = 20 * 1024 * 1024
    log_backup_count: int = 5
    log_bodies: bool = True

    # --- Web-мониторинг ---
    web_host: str = "127.0.0.1"
    web_port: int = 8000

    sources: dict[str, str] = field(default_factory=dict)
    env_file: str = ""

    @property
    def masked_token(self) -> str:
        if not self.token:
            return "<не задан>"
        if len(self.token) <= 16:
            return "***"
        return f"{self.token[:8]}…{self.token[-6:]} ({len(self.token)} симв.)"

    @property
    def attempts_per_request(self) -> int:
        """Первая попытка + max_retries ретраев (после них ошибка фиксируется)."""
        return 1 + max(0, self.max_retries)

    @property
    def marked_set(self) -> set[str]:
        """Артикулы маркированных товаров в нижнем регистре: сравниваем без учёта регистра."""
        return {str(c).strip().casefold() for c in self.marked_vendor_codes if str(c).strip()}

    def is_marked(self, vendor_code: str) -> bool:
        """True, если артикул требует код маркировки Честного знака на каждую единицу."""
        return bool(vendor_code) and str(vendor_code).strip().casefold() in self.marked_set

    def marketplace_url(self, path: str) -> str:
        return self.marketplace_api_url.rstrip("/") + path

    def content_url(self, path: str) -> str:
        return self.content_api_url.rstrip("/") + path

    def common_url(self, path: str) -> str:
        return self.common_api_url.rstrip("/") + path


    def validate(self) -> list[str]:
        """Возвращает список фатальных проблем конфигурации (пусто = всё в порядке)."""
        problems: list[str] = []
        if not self.token:
            problems.append("Не задан WB_TOKEN (файл .env или переменная окружения)")
        if not 1 <= self.batch_size <= 1000:
            problems.append(f"WB_BATCH_SIZE должен быть 1..1000 (сейчас {self.batch_size})")
        if self.max_retries < 0:
            problems.append("WB_MAX_RETRIES не может быть отрицательным")
        if self.sync_interval < 1:
            problems.append(f"SYNC_INTERVAL_SECONDS должен быть >= 1 (сейчас {self.sync_interval})")
        if not 0 < self.reset_guard_ratio <= 1:
            problems.append("RESET_GUARD_RATIO должен быть в диапазоне 0..1")
        if self.conflict_policy not in ("zero", "min", "max"):
            problems.append(f"CONFLICT_POLICY должен быть zero|min|max (сейчас {self.conflict_policy!r})")
        for part in re.split(r"[;,\n]", self.warehouse_map_raw or ""):
            part = part.strip()
            if not part:
                continue
            name, _, wid = part.partition("=")
            if not name.strip() or not wid.strip().isdigit():
                problems.append(f"WAREHOUSE_MAP: пара {part!r} не разбирается (нужно «ИмяСклада=warehouseId»)")
        if self.supply_create and not self.marked_set:
            problems.append("SUPPLY_CREATE=true, но MARKED_VENDOR_CODES пуст — собирать в поставку нечего")
        if self.max_requests_per_pass < 1:
            problems.append("WB_MAX_REQUESTS_PER_PASS должен быть >= 1")
        for url in (self.marketplace_api_url, self.content_api_url, self.common_api_url):
            if not url.startswith("http"):
                problems.append(f"Некорректный адрес API: {url!r}")
        return problems

    def public_dict(self) -> dict:
        """Настройки для веба и логов: токен только в замаскированном виде."""
        return {
            "token": self.masked_token,
            "content_api_url": self.content_api_url,
            "marketplace_api_url": self.marketplace_api_url,
            "common_api_url": self.common_api_url,
            "warehouse_id": self.warehouse_id,
            "warehouse_map": self.warehouse_map,
            "stocks_csv_path": str(self.stocks_csv_path),
            "sync_interval": self.sync_interval,
            "batch_size": self.batch_size,
            "max_retries": self.max_retries,
            "attempts_per_request": self.attempts_per_request,
            "catalog_ttl": self.catalog_ttl,
            "isolate_errors": self.isolate_errors,
            "conflict_policy": self.conflict_policy,
            "marked_vendor_codes": self.marked_vendor_codes,
            "marking_codes_path": str(self.marking_codes_path),
            "supply_create": self.supply_create,
            "reset_guard_ratio": self.reset_guard_ratio,
            "require_confirmation": self.require_confirmation,
            "auto_confirm_reset": self.auto_confirm_reset,
            "max_requests_per_pass": self.max_requests_per_pass,
            "marketplace_rps": self.marketplace_rps,
            "content_rps": self.content_rps,
            "db_path": str(self.db_path),
            "log_dir": str(self.log_dir),
            "web": f"{self.web_host}:{self.web_port}",
            "env_file": self.env_file or "(не найден, используются окружение/дефолты)",
        }


def load_settings(cli: dict | None = None, env_file: Path | str | None = None) -> Settings:
    """Собирает настройки: CLI -> переменные окружения -> .env -> дефолты.

    Ключи cli — имена argparse-параметров из CLI_KEYS (token, warehouse_id, csv, interval, ...).
    """
    cli = cli or {}
    env_path = Path(env_file) if env_file is not None else DEFAULT_ENV_FILE
    file_env = _read_env_file(env_path)
    sources: dict[str, str] = {}

    def pick(name: str):
        cli_key = CLI_KEYS.get(name, name.lower())
        if cli_key in cli and cli[cli_key] is not None:
            sources[name] = "cli"
            return cli[cli_key]
        if os.environ.get(name):
            sources[name] = "env"
            return os.environ[name]
        if name in file_env:
            sources[name] = ".env"
            return file_env[name]
        sources[name] = "default"
        return DEFAULTS.get(name, "")

    def as_str(name: str) -> str:
        return str(pick(name)).strip()

    def as_int(name: str) -> int:
        return _to_int(pick(name), _to_int(DEFAULTS.get(name), 0))

    def as_float(name: str) -> float:
        return _to_float(pick(name), _to_float(DEFAULTS.get(name), 0.0))

    def as_bool(name: str) -> bool:
        return _to_bool(pick(name), _to_bool(DEFAULTS.get(name), False))

    wh_raw = as_str("WB_WAREHOUSE_ID")
    return Settings(
        token=as_str("WB_TOKEN"),
        content_api_url=as_str("WB_CONTENT_API_URL"),
        marketplace_api_url=as_str("WB_MARKETPLACE_API_URL"),
        common_api_url=as_str("WB_COMMON_API_URL"),
        warehouse_id=_to_int(wh_raw, 0) or None,
        warehouse_map=parse_warehouse_map(as_str("WAREHOUSE_MAP")),
        warehouse_map_raw=as_str("WAREHOUSE_MAP"),
        stocks_csv_path=_abs_path(as_str("STOCKS_CSV_PATH")),
        file_stability_delay=as_float("FILE_STABILITY_DELAY"),
        sync_interval=as_float("SYNC_INTERVAL_SECONDS"),
        batch_size=as_int("WB_BATCH_SIZE"),
        max_retries=as_int("WB_MAX_RETRIES"),
        max_amount=as_int("WB_MAX_AMOUNT"),
        catalog_ttl=as_float("CATALOG_TTL_SECONDS"),
        isolate_errors=as_bool("WB_ISOLATE_ERRORS"),
        reset_guard_ratio=as_float("RESET_GUARD_RATIO"),
        require_confirmation=as_bool("REQUIRE_CONFIRMATION"),
        auto_confirm_reset=as_bool("AUTO_CONFIRM_RESET"),
        conflict_policy=as_str("CONFLICT_POLICY").lower() or "zero",
        marked_vendor_codes=split_list(as_str("MARKED_VENDOR_CODES")),
        marking_codes_path=_abs_path(as_str("MARKING_CODES_PATH")),
        supply_create=as_bool("SUPPLY_CREATE"),
        max_requests_per_pass=as_int("WB_MAX_REQUESTS_PER_PASS"),
        http_timeout=as_float("WB_HTTP_TIMEOUT"),
        connect_timeout=as_float("WB_CONNECT_TIMEOUT"),
        marketplace_rps=as_float("WB_MARKETPLACE_RPS"),
        content_rps=as_float("WB_CONTENT_RPS"),
        backoff_base=as_float("WB_BACKOFF_BASE"),
        backoff_cap=as_float("WB_BACKOFF_CAP"),
        rate_cooldown=as_float("WB_RATE_COOLDOWN"),
        db_path=_abs_path(as_str("DB_PATH")),
        log_dir=_abs_path(as_str("LOG_DIR")),
        log_max_bytes=as_int("LOG_MAX_BYTES"),
        log_backup_count=as_int("LOG_BACKUP_COUNT"),
        log_bodies=as_bool("LOG_BODIES"),
        web_host=as_str("WEB_HOST"),
        web_port=as_int("WEB_PORT"),
        sources=sources,
        env_file=str(env_path) if Path(env_path).is_file() else "",
    )


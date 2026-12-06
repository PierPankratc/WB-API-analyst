"""Сборка всех объектов сервиса в один контейнер (используется CLI и web-приложением)."""
from __future__ import annotations

from dataclasses import dataclass

from .audit import HttpAudit, setup_logging
from .config import Settings
from .storage import Store
from .sync_service import Scheduler, SyncService
from .wb_client import WBClient


@dataclass
class Runtime:
    settings: Settings
    store: Store
    audit: HttpAudit
    client: WBClient
    service: SyncService
    scheduler: Scheduler
    logger: object


def create_runtime(settings: Settings) -> Runtime:
    """Создаёт хранилище, логгер, HTTP-клиент, сервис и планировщик."""
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    logger = setup_logging(settings.log_dir, settings.log_max_bytes, settings.log_backup_count)
    store = Store(settings.db_path)
    audit = HttpAudit(settings.log_dir, settings.log_max_bytes, settings.log_backup_count, settings.log_bodies)
    client = WBClient(settings, audit)
    service = SyncService(settings, store, client, audit, logger)
    scheduler = Scheduler(service, logger)
    logger.info(
        "RUNTIME_READY база=%s логи=%s выгрузка=%s интервал=%.0fс склад=%s",
        settings.db_path,
        settings.log_dir,
        settings.stocks_csv_path,
        settings.sync_interval,
        settings.warehouse_id if settings.warehouse_id else "не задан (будет определён при проходе)",
    )
    return Runtime(settings, store, audit, client, service, scheduler, logger)


async def shutdown_runtime(rt: Runtime) -> None:
    """Корректно закрывает HTTP-клиент и базу. Идемпотентно (вызывается из lifespan и из main)."""
    if getattr(rt, "_closed", False):
        return
    rt._closed = True  # type: ignore[attr-defined]
    try:
        await rt.client.aclose()
    finally:
        rt.store.close()

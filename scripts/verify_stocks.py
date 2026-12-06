"""Сверка (только чтение): совпадают ли остатки на складе WB с планом из stocks.csv.

    python scripts/verify_stocks.py

Полезно после «Проверки» бота и на созвоне: показывает, что реально лежит на складе WB и
сколько позиций расходятся с выгрузкой. В WB не пишет: используются GET списка складов,
POST чтения остатков и кэш карточек. Код возврата 0 — расхождений нет.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    except (AttributeError, OSError):  # pragma: no cover
        pass

from app.config import load_settings
from app.csv_parser import read_csv_file
from app.runtime import create_runtime, shutdown_runtime
from app.sync_service import MODE_DELTA


async def main() -> int:
    settings = load_settings()
    rt = create_runtime(settings)
    try:
        catalog = await rt.service.ensure_catalog()
        snap = read_csv_file(settings.stocks_csv_path, settings.max_amount)
        plan = rt.service.build_plan(snap, catalog, MODE_DELTA)
        current = await rt.client.get_stocks(settings.warehouse_id, list(plan.desired))
        mismatch = []
        for cid, want in plan.desired.items():
            have = current.get(cid)
            if have is None:
                if want != 0:
                    mismatch.append((cid, plan.sku_of.get(cid, ""), want, "нет записи на складе"))
            elif have != want:
                mismatch.append((cid, plan.sku_of.get(cid, ""), want, have))
        print(f"Склад: {settings.warehouse_id}")
        print(f"Позиций в плане: {len(plan.desired)}, прочитано с WB: {len(current)}")
        print(f"Расхождений: {len(mismatch)}")
        for row in mismatch[:15]:
            print(f"   chrtId={row[0]} баркод={row[1]} план={row[2]} факт={row[3]}")
        print(f"Непустых записей на складе сейчас: {sum(1 for v in current.values() if v > 0)}")
        print("В WB ничего не изменялось: только чтение складов, карточек и остатков.")
        return 0 if not mismatch else 1
    finally:
        await shutdown_runtime(rt)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

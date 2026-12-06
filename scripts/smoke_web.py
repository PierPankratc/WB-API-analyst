#!/usr/bin/env python3
"""Поднимает настоящий сервис (uvicorn) и проверяет страницу мониторинга и HTTP-API.

    python scripts/smoke_web.py [--port 8017] [--wait 40]

Ничего в WB не изобретает: делает обычный запуск `python -m app.main`, ждёт первого
прохода, скачивает /, /health, /api/status, /api/runs, /api/audit, сохраняет HTML
в logs/dashboard_preview.html и печатает, что на странице видно.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def get(url: str) -> tuple[int, str]:
    with urllib.request.urlopen(url, timeout=10) as resp:
        return resp.status, resp.read().decode("utf-8", "replace")


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, OSError):  # pragma: no cover
            pass
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8017)
    parser.add_argument("--wait", type=float, default=60.0, help="сколько секунд ждать первый проход")
    args = parser.parse_args()

    base = f"http://127.0.0.1:{args.port}"
    log_dir = ROOT / "logs"
    log_dir.mkdir(exist_ok=True)
    child_log = log_dir / "smoke_child.log"
    with child_log.open("w", encoding="utf-8", errors="replace") as child_out:
        proc = subprocess.Popen(
            [sys.executable, "-u", "-m", "app.main", "--port", str(args.port)],
            cwd=ROOT,
            stdout=child_out,
            stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.time() + args.wait
            health = None
            while time.time() < deadline:
                if proc.poll() is not None:
                    print(f"СЕРВИС УШЁЛ с кодом {proc.returncode}, вывод: {child_log}")
                    print(child_log.read_text(encoding="utf-8", errors="replace")[-2000:])
                    return 1
                try:
                    status, body = get(f"{base}/health")
                    health = json.loads(body)
                    print(f"health: HTTP {status} {health}")
                    break
                except (urllib.error.URLError, ConnectionError, TimeoutError):
                    time.sleep(0.4)
            if health is None:
                print(f"Страница не ответила за {args.wait} с; вывод сервиса: {child_log}")
                print(child_log.read_text(encoding="utf-8", errors="replace")[-2000:])
                return 1

            # ждём завершения первого прохода, чтобы превью показало реальную статистику
            deadline = time.time() + 60
            while time.time() < deadline:
                _, body = get(f"{base}/api/status")
                snap0 = json.loads(body)
                if not snap0.get("running") and snap0.get("latest_run"):
                    break
                time.sleep(1.0)
            page_status, page = get(base + "/")
            (log_dir / "dashboard_preview.html").write_text(page, encoding="utf-8")
            _, status_body = get(f"{base}/api/status")
            snap = json.loads(status_body)
            _, runs_body = get(f"{base}/api/runs?limit=5")
            runs = json.loads(runs_body)["runs"]
            _, audit_body = get(f"{base}/api/audit?limit=6")
            audit = json.loads(audit_body)["entries"]

            checks = {
                "страница 200": page_status == 200,
                "есть заголовок": "Сервис остатков Wildberries" in page,
                "есть блок сводки": ">Сводка<" in page,
                "есть блок «что не прошло»": "Что не прошло" in page,
                "есть блок проблем данных": "Проблемы данных" in page,
                "есть история проходов": "История проходов" in page,
                "токен замаскирован": snap.get("settings", {}).get("token", "").endswith("симв.)"),
                "проход в истории есть": bool(runs),
                "аудит не пуст": bool(audit),
            }
            last = runs[0] if runs else {}
            print("-" * 70)
            for name, ok in checks.items():
                print(f"  [{'OK ' if ok else 'ПРОВАЛ'}] {name}")
            print("-" * 70)
            print(
                f"последний проход: id={last.get('id')} статус={last.get('status')} "
                f"обновлено={last.get('updated')} без изменений={last.get('unchanged')} "
                f"не прошло={last.get('failed')} длительность={last.get('duration_ms')} мс"
            )
            client = snap.get("client", {})
            print(
                f"запросов WB: {client.get('requests')}, ретраев: {client.get('retries')}, "
                f"429: {client.get('rate_limited')}"
            )
            print(f"HTML страницы: {log_dir / 'dashboard_preview.html'} ({len(page)} байт)")
            print("операции аудита:", ", ".join(f"{e.get('op')}#{e.get('status', '-')}" for e in audit))
            return 0 if all(checks.values()) else 1
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:  # pragma: no cover
                proc.kill()


if __name__ == "__main__":
    sys.exit(main())

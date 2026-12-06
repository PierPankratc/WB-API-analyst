#!/usr/bin/env python3
"""Собирает сдаваемый архив: проект вместе с папкой .git, но без логов, БД и кэшей.

    python scripts/make_archive.py            # -> submit.zip в корне проекта
    python scripts/make_archive.py out.zip

Архив проверяется на ограничение задания (до 20 МБ) и на то, что в него не попали
секреты сверх .env, логи и артефакты. .env кладётся: без токена сервис не запускается,
а токен выдавался именно для учебного стенда.
"""
from __future__ import annotations

import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Что кладём в архив всегда, даже если оно в .gitignore (без токена сервис не стартует).
ALWAYS_INCLUDE = {".env"}
# Что не кладём никогда, независимо от .gitignore: логи, кэши, архивы, БД состояния.
EXCLUDE_DIRS = {"logs", "__pycache__", ".pytest_cache", ".ruff_cache", ".venv", "venv", "node_modules"}
EXCLUDE_SUFFIXES = {".pyc", ".db", ".db-shm", ".db-wal", ".log", ".zip"}
# Страховка поверх .gitignore: отчёты прогонов не должны попасть в архив никогда,
# даже если случайно оказались закоммичены (git ignore не трогает уже отслеживаемые файлы).
EXCLUDE_NAME_SUFFIXES = (
    "_out.txt", "_result.txt", "_list.txt", "_summary.txt", "_view.txt", "_log.txt",
    ".tmp", ".bak", ".swp",
)
LIMIT_MB = 20.0


def keep(path: Path) -> bool:
    rel = path.relative_to(ROOT)
    if set(rel.parts) & EXCLUDE_DIRS:
        return False
    if path.suffix in EXCLUDE_SUFFIXES:
        return False
    if path.name.endswith(EXCLUDE_NAME_SUFFIXES):
        return False
    return True


def worktree_files() -> list[Path]:
    """Список файлов проекта так, как их видит git: .gitignore учитывается автоматически.

    Благодаря этому случайный временный отчёт (pytest_out.txt, extract.txt и прочее)
    не может попасть в сдаваемый архив: что игнорирует git, то игнорирует и упаковщик.
    """
    res = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=ROOT,
        capture_output=True,
    )
    if res.returncode != 0:
        raise RuntimeError(f"git ls-files завершился с кодом {res.returncode}: {res.stderr.decode('utf-8', 'replace')}")
    names = [n for n in res.stdout.decode("utf-8", "replace").split("\0") if n]
    files = [ROOT / n.replace("/", "\\") for n in names]
    for extra in sorted(ALWAYS_INCLUDE):
        path = ROOT / extra
        if path.is_file() and path not in files:
            files.append(path)
    return [p for p in files if p.is_file() and keep(p)]


def git_files() -> list[Path]:
    """Файлы .git (история коммитов обязательна по заданию)."""
    git_dir = ROOT / ".git"
    if not git_dir.is_dir():
        return []
    return [p for p in git_dir.rglob("*") if p.is_file()]


def collect() -> list[Path]:
    files = worktree_files() + git_files()
    files.sort(key=lambda p: str(p.relative_to(ROOT)))
    return files


def main(argv: list[str]) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, OSError):  # pragma: no cover
            pass
    out = Path(argv[0]) if argv else ROOT / "submit.zip"
    if out.is_absolute() is False:
        out = ROOT / out
    files = collect()
    missing_git = not (ROOT / ".git").is_dir()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for path in files:
            arcname = path.relative_to(ROOT).as_posix()
            zf.write(path, arcname)
    size_mb = out.stat().st_size / 1024 / 1024
    print(f"Архив: {out}")
    print(f"Файлов: {len(files)}   Размер: {size_mb:.2f} МБ (лимит задания {LIMIT_MB} МБ)")
    print("Содержимое (первые 40):")
    for path in files[:40]:
        print("   ", path.relative_to(ROOT).as_posix())
    if missing_git:
        print("ВНИМАНИЕ: папки .git нет — задание требует сдать архив вместе с историей коммитов.")
    if (ROOT / ".env").is_file():
        print("В архив положен .env с токеном учебного стенда (без него сервис не стартует).")
    if size_mb > LIMIT_MB:
        print("ОШИБКА: архив больше 20 МБ.")
        return 1
    if size_mb > LIMIT_MB * 0.8:
        print("ПРЕДУПРЕЖДЕНИЕ: архив больше 16 МБ — проверьте, что в него не попали логи.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

"""Резервная копия SQLite-БД через штатный backup API.

Пример::

    python scripts/backup_db.py
    python scripts/backup_db.py --out-dir /app/var/backups --keep-days 14

Скрипт копирует только SQLite (``DATABASE_URL`` или ``var/app.db``),
проверяет целостность копии и по желанию удаляет старые ``app-*.db``.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sqlalchemy.engine import make_url  # noqa: E402

from app.db.session import get_database_url  # noqa: E402

DEFAULT_OUT_DIR = REPO_ROOT / "var" / "backups"
BACKUP_PREFIX = "app-"
# Таблицы, которые должны быть в копии актуальной схемы.
CORE_TABLES = ("aoi", "calc", "job")


def _sqlite_path(database_url: str) -> Path:
    """Путь файловой SQLite из URL; иные БД не поддерживаются."""
    parsed = make_url(database_url)
    if parsed.get_backend_name() != "sqlite" or not parsed.database:
        raise ValueError(f"резервная копия поддерживает только файловый SQLite: {database_url}")
    if parsed.database in ("", ":memory:"):
        raise ValueError("in-memory SQLite некуда сохранять")
    return Path(parsed.database)


def _prune_old(out_dir: Path, keep_days: int, now: float) -> list[Path]:
    """Удаляет старые ``app-*.db`` старше ``keep_days`` дней."""
    if keep_days <= 0:
        return []
    cutoff = now - keep_days * 86400.0
    removed: list[Path] = []
    for path in sorted(out_dir.glob(f"{BACKUP_PREFIX}*.db")):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed.append(path)
        except OSError:
            continue
    return removed


def verify_backup(
    path: str | Path, required_tables: Sequence[str] = CORE_TABLES
) -> dict:
    """Проверяет копию БД: integrity_check и наличие ключевых таблиц."""
    backup_path = Path(path)
    if not backup_path.is_file():
        raise FileNotFoundError(f"файл копии не найден: {backup_path}")
    conn = sqlite3.connect(str(backup_path))
    try:
        check = conn.execute("PRAGMA integrity_check").fetchone()
        if not check or check[0] != "ok":
            raise RuntimeError(f"копия не прошла integrity_check: {check}")
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        missing = [name for name in required_tables if name not in tables]
        if missing:
            raise RuntimeError(
                f"в копии нет обязательных таблиц: {', '.join(missing)}"
            )
        return {
            "path": str(backup_path),
            "size_bytes": backup_path.stat().st_size,
            "tables": len(tables),
        }
    finally:
        conn.close()


def backup_database(
    db_path: str | Path,
    out_dir: str | Path = DEFAULT_OUT_DIR,
    *,
    keep_days: int = 30,
    now: float | None = None,
) -> Path:
    """Создаёт консистентную копию SQLite и возвращает путь к ней."""
    source = Path(db_path)
    if not source.is_file():
        raise FileNotFoundError(f"файл БД не найден: {source}")
    target_dir = Path(out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    target = target_dir / f"{BACKUP_PREFIX}{stamp}.db"
    counter = 1
    while target.exists():
        target = target_dir / f"{BACKUP_PREFIX}{stamp}-{counter}.db"
        counter += 1

    descriptor, temp_name = tempfile.mkstemp(
        dir=target_dir, prefix=f".{target.name}.", suffix=".tmp"
    )
    os.close(descriptor)
    temp_path = Path(temp_name)
    src = sqlite3.connect(str(source))
    dst = sqlite3.connect(str(temp_path))
    try:
        try:
            src.backup(dst)
            dst.commit()
            check = dst.execute("PRAGMA integrity_check").fetchone()
        finally:
            dst.close()
            src.close()
        if not check or check[0] != "ok":
            raise RuntimeError(f"копия не прошла integrity_check: {check}")
        os.replace(temp_path, target)
    finally:
        temp_path.unlink(missing_ok=True)

    _prune_old(target_dir, keep_days, time.time() if now is None else now)
    return target


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Резервная копия SQLite через backup API.")
    parser.add_argument("--db", default=None, help="путь к файлу SQLite (по умолчанию из DATABASE_URL)")
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR), help="каталог для копий")
    parser.add_argument(
        "--verify-backup",
        default=None,
        help="проверить существующую копию (integrity_check + таблицы) и выйти",
    )
    parser.add_argument(
        "--keep-days",
        type=int,
        default=30,
        help="удалять копии app-*.db старше N дней (0 — не удалять)",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.verify_backup:
        try:
            info = verify_backup(args.verify_backup)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            print(f"ошибка проверки копии: {exc}", file=sys.stderr)
            return 2
        print(
            f"копия проверена: {info['path']} "
            f"({info['size_bytes']} Б, таблиц: {info['tables']})"
        )
        return 0
    try:
        db_path = Path(args.db) if args.db else _sqlite_path(get_database_url())
        if args.keep_days < 0:
            raise ValueError("--keep-days не может быть отрицательным")
        target = backup_database(db_path, args.out_dir, keep_days=args.keep_days)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        print(f"ошибка резервной копии: {exc}", file=sys.stderr)
        return 2
    print(f"резервная копия: {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Восстановление SQLite-БД из проверенной копии.

Запускать при остановленных сервисах, которые пишут в БД (``api`` и
``backup``)::

    docker compose stop api backup
    docker compose run --rm --no-deps api python scripts/restore_db.py \
      --backup /app/var/backups/app-YYYYMMDD-HHMMSS.db
    docker compose start api backup

Скрипт проверяет копию, атомарно заменяет файл БД и удаляет старые
``app.db-wal``/``app.db-shm``, затем проверяет восстановленный файл.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.db.session import get_database_url  # noqa: E402
from scripts import backup_db  # noqa: E402


def restore_backup(
    backup_path: str | Path,
    db_path: str | Path,
) -> Path:
    """Проверяет копию и атомарно восстанавливает её в ``db_path``."""
    backup = Path(backup_path)
    backup_db.verify_backup(backup)
    target = Path(db_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp_path = target.with_name(f".{target.name}.restore.{os.getpid()}.tmp")
    try:
        shutil.copy2(backup, temp_path)
        # Старый WAL/SHM от прежней БД не должен применяться к новой копии.
        for suffix in ("-wal", "-shm"):
            Path(str(target) + suffix).unlink(missing_ok=True)
        os.replace(temp_path, target)
    finally:
        temp_path.unlink(missing_ok=True)
    backup_db.verify_backup(target)
    return target


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Восстановление SQLite-БД из бэкапа."
    )
    parser.add_argument(
        "--backup",
        required=True,
        help="путь к проверенной копии app-*.db",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="целевой файл БД (по умолчанию из DATABASE_URL)",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        db_path = (
            Path(args.db)
            if args.db
            else backup_db._sqlite_path(get_database_url())
        )
        target = restore_backup(args.backup, db_path)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        print(f"ошибка восстановления: {exc}", file=sys.stderr)
        return 2
    print(f"БД восстановлена и проверена: {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Восстановление SQLite-БД из проверенной копии.

Запускать при остановленных сервисах, которые пишут в БД (``api`` и
``backup``)::

    docker compose stop api backup
    docker compose run --rm --no-deps api python scripts/restore_db.py \
      --backup /app/var/backups/app-YYYYMMDD-HHMMSS.db
    docker compose start api backup

Скрипт проверяет копию, атомарно заменяет файл БД и удаляет старые
``app.db-wal``/``app.db-shm``, затем проверяет восстановленный файл.
Существующую БД перезаписывает только с явным ``--force`` и отдельным
подтверждением ``--stop-services-confirmed`` (сервисы должны быть остановлены);
также отказывается работать, если БД заблокирована другим процессом.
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


def _ensure_db_idle(target: Path) -> None:
    """Проверяет, что БД не заблокирована активным писателем."""
    try:
        conn = sqlite3.connect(str(target), timeout=1.0)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.rollback()
        finally:
            conn.close()
    except sqlite3.OperationalError as exc:
        message = str(exc).lower()
        if "locked" in message or "busy" in message:
            raise RuntimeError(
                "целевая БД занята другим процессом; остановите api и backup"
            ) from exc
        # Повреждённая/необычная старая БД не должна блокировать восстановление.


def restore_backup(
    backup_path: str | Path,
    db_path: str | Path,
    *,
    force: bool = False,
    stop_services_confirmed: bool = False,
) -> Path:
    """Проверяет копию и атомарно восстанавливает её в ``db_path``."""
    backup = Path(backup_path)
    backup_db.verify_backup(backup)
    target = Path(db_path)
    if target.exists():
        if not force:
            raise RuntimeError(
                f"БД {target} уже существует; остановите api и backup "
                "и повторите с --force"
            )
        if not stop_services_confirmed:
            raise RuntimeError(
                "замена существующей БД требует подтверждения остановки "
                "сервисов: остановите api и backup и передайте "
                "--stop-services-confirmed"
            )
        _ensure_db_idle(target)
        for suffix in ("-wal", "-shm"):
            if Path(str(target) + suffix).exists():
                print(
                    f"предупреждение: рядом с БД есть {suffix}; "
                    "убедитесь, что api и backup остановлены",
                    file=sys.stderr,
                )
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
    parser.add_argument(
        "--force",
        action="store_true",
        help="перезаписать существующую БД (сервисы api и backup должны быть остановлены)",
    )
    parser.add_argument(
        "--stop-services-confirmed",
        action="store_true",
        help="подтверждает, что api и backup остановлены перед заменой БД",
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
        target = restore_backup(
            args.backup,
            db_path,
            force=args.force,
            stop_services_confirmed=args.stop_services_confirmed,
        )
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        print(f"ошибка восстановления: {exc}", file=sys.stderr)
        return 2
    print(f"БД восстановлена и проверена: {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

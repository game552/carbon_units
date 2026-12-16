"""Проверка эксплуатационного состояния сервиса (диск, кэш, failed-задания).

Пример::

    python scripts/check_runtime.py --min-free-mb 200 --max-failed-jobs 20

Коды возврата: 0 — всё в норме, 1 — есть проблемы, 2 — ошибка проверки.
"""

from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sqlalchemy.engine import make_url  # noqa: E402

from app.db.session import RUNTIME_DIR, get_database_url  # noqa: E402


def _dir_size_mb(path: Path) -> float:
    """Размер файла или каталога в МБ (отсутствует — 0)."""
    if not path.exists():
        return 0.0
    if path.is_file():
        try:
            return path.stat().st_size / (1024.0 * 1024.0)
        except OSError:
            return 0.0
    total = 0
    for item in path.rglob("*"):
        try:
            if item.is_file():
                total += item.stat().st_size
        except OSError:
            continue
    return total / (1024.0 * 1024.0)


def _sqlite_path(database_url: str) -> Path:
    """Путь файловой SQLite из URL."""
    parsed = make_url(database_url)
    if parsed.get_backend_name() != "sqlite" or not parsed.database:
        raise ValueError(f"ожидается файловый SQLite: {database_url}")
    if parsed.database in ("", ":memory:"):
        raise ValueError("in-memory SQLite не проверяется")
    return Path(parsed.database)


def _failed_jobs_count(db_path: Path) -> int:
    """Число заданий в статусе ``failed``."""
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM job WHERE status = 'failed'"
        ).fetchone()
        return int(row[0] or 0) if row else 0
    finally:
        conn.close()


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Проверка состояния сервиса.")
    parser.add_argument(
        "--var-dir",
        default=str(RUNTIME_DIR),
        help="каталог var (БД, кэш, бэкапы)",
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="URL БД (по умолчанию DATABASE_URL или var/app.db)",
    )
    parser.add_argument("--min-free-mb", type=float, default=200.0)
    parser.add_argument("--max-requests-mb", type=float, default=4096.0)
    parser.add_argument("--max-failed-jobs", type=int, default=20)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    var_dir = Path(args.var_dir)
    if not var_dir.is_dir():
        print(f"каталог var не найден: {var_dir}", file=sys.stderr)
        return 2
    try:
        db_path = _sqlite_path(args.database_url or get_database_url())
        if not db_path.is_file():
            print(f"файл БД не найден: {db_path}", file=sys.stderr)
            return 2
        failed_jobs = _failed_jobs_count(db_path)
        free_mb = shutil.disk_usage(var_dir).free / (1024.0 * 1024.0)
        requests_mb = _dir_size_mb(var_dir / "requests")
        backups_mb = _dir_size_mb(var_dir / "backups")
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        print(f"ошибка проверки: {exc}", file=sys.stderr)
        return 2

    print(
        f"свободно={free_mb:.1f} МБ, "
        f"db={_dir_size_mb(db_path):.1f} МБ, "
        f"requests={requests_mb:.1f} МБ, "
        f"backups={backups_mb:.1f} МБ, "
        f"failed_jobs={failed_jobs}"
    )
    problems: list[str] = []
    if args.min_free_mb > 0 and free_mb < args.min_free_mb:
        problems.append(f"мало места: {free_mb:.1f} < {args.min_free_mb:g} МБ")
    if args.max_requests_mb > 0 and requests_mb > args.max_requests_mb:
        problems.append(
            f"кэш запросов велик: {requests_mb:.1f} > {args.max_requests_mb:g} МБ"
        )
    if args.max_failed_jobs >= 0 and failed_jobs > args.max_failed_jobs:
        problems.append(
            f"failed-заданий {failed_jobs} > {args.max_failed_jobs}"
        )
    if problems:
        print("проблемы: " + "; ".join(problems))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

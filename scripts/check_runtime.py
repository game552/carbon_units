"""Проверка эксплуатационного состояния сервиса (диск, кэш, failed-задания).

Пример::

    python scripts/check_runtime.py --min-free-mb 200 --max-failed-jobs 20

Коды возврата: 0 — всё в норме, 1 — есть проблемы, 2 — ошибка проверки.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sqlalchemy.engine import make_url  # noqa: E402

from app.db.session import RUNTIME_DIR, get_database_url  # noqa: E402

# Предел числа записей при обходе каталога: мониторинг не должен сам
# подвешивать диск на огромном var/requests.
SCAN_ENTRY_LIMIT = 5000


def _dir_size_mb(
    path: Path, *, max_entries: int = SCAN_ENTRY_LIMIT
) -> tuple[float, bool]:
    """Размер файла/каталога в МБ и признак обрыва обхода по лимиту записей."""
    if not path.exists():
        return 0.0, False
    if path.is_file():
        try:
            return path.stat().st_size / (1024.0 * 1024.0), False
        except OSError:
            return 0.0, False
    limit = max(1, int(max_entries))
    total = 0
    seen = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    seen += 1
                    if seen > limit:
                        return total / (1024.0 * 1024.0), True
                    try:
                        if entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                        elif entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                    except OSError:
                        continue
        except OSError:
            continue
    return total / (1024.0 * 1024.0), False


def _sqlite_path(database_url: str) -> Path:
    """Путь файловой SQLite из URL."""
    parsed = make_url(database_url)
    if parsed.get_backend_name() != "sqlite" or not parsed.database:
        raise ValueError(f"ожидается файловый SQLite: {database_url}")
    if parsed.database in ("", ":memory:"):
        raise ValueError("in-memory SQLite не проверяется")
    return Path(parsed.database)


def _failed_jobs_count(db_path: Path, since_hours: float = 24.0) -> int:
    """Число заданий ``failed`` за последние ``since_hours`` часов."""
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
        hours=since_hours
    )
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM job "
            "WHERE status = 'failed' "
            "AND COALESCE(finished_at, created_at) >= ?",
            (cutoff.strftime("%Y-%m-%d %H:%M:%S"),),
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
    parser.add_argument(
        "--max-requests-entries",
        type=int,
        default=SCAN_ENTRY_LIMIT,
        help="лимит записей при обходе var/requests; при превышении — проблема",
    )
    parser.add_argument("--max-failed-jobs", type=int, default=20)
    parser.add_argument(
        "--failed-window-hours",
        type=float,
        default=24.0,
        help="окно подсчёта failed-заданий, часы",
    )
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
        failed_jobs = _failed_jobs_count(
            db_path, since_hours=args.failed_window_hours
        )
        free_mb = shutil.disk_usage(var_dir).free / (1024.0 * 1024.0)
        requests_mb, requests_truncated = _dir_size_mb(
            var_dir / "requests",
            max_entries=args.max_requests_entries,
        )
        backups_mb, _ = _dir_size_mb(var_dir / "backups")
        db_mb, _ = _dir_size_mb(db_path)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        print(f"ошибка проверки: {exc}", file=sys.stderr)
        return 2

    requests_label = (
        f"{requests_mb:.1f} МБ (обход прерван на "
        f"{max(1, args.max_requests_entries)} записях)"
        if requests_truncated
        else f"{requests_mb:.1f} МБ"
    )
    print(
        f"свободно={free_mb:.1f} МБ, "
        f"db={db_mb:.1f} МБ, "
        f"requests={requests_label}, "
        f"backups={backups_mb:.1f} МБ, "
        f"failed_jobs(за {args.failed_window_hours:g} ч)={failed_jobs}"
    )
    problems: list[str] = []
    if args.min_free_mb > 0 and free_mb < args.min_free_mb:
        problems.append(f"мало места: {free_mb:.1f} < {args.min_free_mb:g} МБ")
    if requests_truncated:
        problems.append(
            "кэш запросов: обход прерван на "
            f"{max(1, args.max_requests_entries)} записях "
            "(--max-requests-entries)"
        )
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

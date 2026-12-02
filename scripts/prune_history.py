"""Удаление старых расчётов и заданий из БД (retention).

Пример:
    .venv/Scripts/python.exe scripts/prune_history.py --days 90 --dry-run
    .venv/Scripts/python.exe scripts/prune_history.py --days 90

Удаляет ``calc`` старше N дней (дочерние ``calc_*`` уходят по CASCADE) и
``job`` старше N дней. По умолчанию ничего не удаляет, пока не указан
``--apply``; ``--dry-run`` показывает только количество.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import timedelta
from pathlib import Path
from typing import Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sqlalchemy import delete, func, select  # noqa: E402

from app.db import models  # noqa: E402
from app.db.base import Base  # noqa: E402
from app.db.session import (  # noqa: E402
    DATABASE_URL_ENV,
    get_default_engine,
    get_default_session_factory,
    reset_default_engine,
)


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Удалить старые расчёты и задания.")
    parser.add_argument("--days", type=int, required=True, help="хранить N дней")
    parser.add_argument("--database-url", default=None, help=f"URL БД (env {DATABASE_URL_ENV})")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="действительно удалить (без флага — только показать)",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.days <= 0:
        print("--days должен быть > 0", file=sys.stderr)
        return 2
    if args.database_url:
        os.environ[DATABASE_URL_ENV] = args.database_url
    reset_default_engine()
    Base.metadata.create_all(get_default_engine())
    cutoff = models.utcnow() - timedelta(days=args.days)
    factory = get_default_session_factory()
    with factory() as session:
        calcs = session.scalar(
            select(func.count()).select_from(models.Calc).where(models.Calc.created_at < cutoff)
        ) or 0
        jobs = session.scalar(
            select(func.count()).select_from(models.Job).where(models.Job.created_at < cutoff)
        ) or 0
        print(f"старше {args.days} дн.: расчётов={calcs}, заданий={jobs}")
        if args.apply:
            session.execute(delete(models.Job).where(models.Job.created_at < cutoff))
            session.execute(delete(models.Calc).where(models.Calc.created_at < cutoff))
            session.commit()
            print("удалено")
        else:
            print("режим проверки: добавьте --apply, чтобы удалить")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

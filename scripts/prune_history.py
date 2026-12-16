"""Удаление старых расчётов и заданий из БД (retention).

Пример:
    .venv/Scripts/python.exe scripts/prune_history.py --days 90 --dry-run
    .venv/Scripts/python.exe scripts/prune_history.py --days 90 --apply

Удаляет завершённые задания (``ok``/``failed``), ``calc`` и провенанс
``data_fragment`` старше N дней (дочерние ``calc_*`` уходят по CASCADE).
Задания ``queued``/``running`` не трогаются. По умолчанию ничего не удаляет, пока не указан ``--apply``;
без флага показывается только количество. Таблицы не создаются: схему
готовит ``alembic upgrade head``.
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

from sqlalchemy import func, inspect, select  # noqa: E402

from app.db import models, repository  # noqa: E402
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

    tables = set(inspect(get_default_engine()).get_table_names())
    if not {"calc", "job", "data_fragment"} <= tables:
        print(
            "таблицы истории не найдены; примените миграции: alembic upgrade head",
            file=sys.stderr,
        )
        return 2

    if args.apply:
        result = repository.prune_history(args.days)
        print(
            f"удалено: расчётов={result['calcs']}, заданий={result['jobs']}, "
            f"фрагментов={result['fragments']}"
        )
        return 0

    cutoff = models.utcnow() - timedelta(days=args.days)
    factory = get_default_session_factory()
    with factory() as session:
        calcs = session.scalar(
            select(func.count())
            .select_from(models.Calc)
            .where(models.Calc.created_at < cutoff)
        ) or 0
        jobs = session.scalar(
            select(func.count())
            .select_from(models.Job)
            .where(
                models.Job.status.in_(("ok", "failed")),
                models.Job.created_at < cutoff,
            )
        ) or 0
        fragments = session.scalar(
            select(func.count())
            .select_from(models.DataFragment)
            .where(models.DataFragment.created_at < cutoff)
        ) or 0
    print(
        f"старше {args.days} дн.: расчётов={calcs}, заданий={jobs}, "
        f"фрагментов={fragments}"
    )
    print("режим проверки: добавьте --apply, чтобы удалить")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

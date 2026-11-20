"""Загрузка справочников из ``app/data`` в БД (E3).

Скрипт импортирует источники, участки с геометрией, параметры методики,
базовую линию, каталог файлов и журнал импорта. Операция идемпотентна:
повторный запуск не создаёт дублей. Для файловых БД схема создаётся, если её
ещё нет; ``--check`` работает только на чтение и ничего не пишет.

Коды возврата:
- ``0`` — импорт выполнен либо ``--check`` подтвердил полноту справочников;
- ``1`` — ``--check`` нашёл неполные справочники;
- ``2`` — ошибка: нет каталога/файлов данных, БД недоступна/не инициализирована.

Примеры::

    python scripts/load_reference_data.py --data-dir app/data
    python scripts/load_reference_data.py --check
    python scripts/load_reference_data.py --force --prune
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Sequence

# Корень репозитория в sys.path: скрипт работает из любого cwd и без PYTHONPATH.
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.db import repository  # noqa: E402  (после настройки sys.path)
from app.db.base import Base  # noqa: E402
from app.db.session import (  # noqa: E402
    DATABASE_URL_ENV,
    get_default_engine,
    reset_default_engine,
)

# Порядок вывода счётчиков (совпадает с порядком импорта).
COUNT_ORDER = (
    "sources",
    "aoi",
    "parameters",
    "baseline",
    "catalog",
    "reference_import",
)


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    """Разбирает аргументы командной строки."""
    parser = argparse.ArgumentParser(
        description=(
            "Загружает справочники (AOI, источники, параметры, baseline, "
            "каталог) из app/data в БД. Повторный запуск идемпотентен."
        )
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="каталог данных (по умолчанию app/data в корне репозитория)",
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help=f"URL БД (по умолчанию из env {DATABASE_URL_ENV} или var/app.db)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="только проверить полноту справочников, ничего не писать",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="повторно импортировать данные даже при свежем журнале импорта",
    )
    parser.add_argument(
        "--prune",
        action="store_true",
        help="удалить строки, которых нет в CSV",
    )
    return parser.parse_args(argv)


def _format_counts(counts: dict[str, int]) -> str:
    """Счётчики таблиц одной строкой в порядке импорта."""
    parts = []
    for key in COUNT_ORDER:
        parts.append(f"{key}={counts.get(key, 0)}")
    if "aoi_with_geometry" in counts:
        parts.append(f"aoi_with_geometry={counts['aoi_with_geometry']}")
    return ", ".join(parts)


def _format_partial(values: dict[str, int]) -> str:
    """Счётчики импорта/удаления (только ненулевые значения)."""
    parts = [f"{key}={value}" for key, value in values.items() if value]
    return ", ".join(parts) if parts else "нет изменений"


def main(argv: Sequence[str] | None = None) -> int:
    """Точка входа скрипта; возвращает код выхода."""
    args = _parse_args(argv)
    if args.database_url:
        os.environ[DATABASE_URL_ENV] = args.database_url
    reset_default_engine()

    try:
        if not args.check:
            # Для новой файловой БД создаём схему; для существующей — no-op.
            Base.metadata.create_all(get_default_engine())
        result = repository.ensure_reference_data(
            data_dir=args.data_dir,
            force=args.force,
            prune=args.prune,
            check=args.check,
        )
    except repository.ReferenceDataError as exc:
        print(f"ошибка: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # непредвиденный сбой (БД, права, схема)
        print(f"ошибка: не удалось загрузить справочники: {exc}", file=sys.stderr)
        return 2

    print(f"каталог данных: {result['data_dir']}")
    print(f"режим: {'проверка' if result['checked'] else 'импорт'}")
    print(f"строки CSV: {_format_partial(result['file_rows'])}")
    print(f"таблицы: {_format_counts(result['counts'])}")
    if not result["checked"]:
        print(f"импортировано: {_format_partial(result['imported'])}")
        if args.prune:
            print(f"удалено: {_format_partial(result['pruned'])}")
        print(f"журнал импорта свежий: {'да' if result['fresh'] else 'нет'}")
    print(
        "справочники полны: "
        + ("да" if result["complete"] else "нет")
    )

    if result["checked"] and not result["complete"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

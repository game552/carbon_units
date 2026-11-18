"""Проверка наличия и провенанса данных проекта (срез S12).

Скрипт сверяет файлы в ``app/data`` с ``file_catalog.csv``: наличие, размер
и SHA-256. Используется :mod:`app.core.catalog`; сетевых вызовов нет,
внешняя загрузка данных отложена. Каталог данных открывается только на
чтение — скрипт ничего в ``app/data`` не пишет.

Коды возврата:
- ``0`` — все записи каталога прошли проверку;
- ``1`` — найдены расхождения (файл отсутствует, размер или SHA-256 не совпал);
- ``2`` — не найден каталог данных/файл каталога или он повреждён.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Sequence

# Корень репозитория в sys.path: скрипт должен работать при запуске
# `python scripts/provision_data.py` из любого cwd и без PYTHONPATH.
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.core.catalog import (  # noqa: E402  (после настройки sys.path)
    CATALOG_FILENAME,
    DEFAULT_DATA_DIR,
    CatalogReport,
    CheckStatus,
    FileCheck,
    load_catalog,
    verify_catalog,
)

# Человекочитаемые названия статусов проверки.
STATUS_LABELS = {
    CheckStatus.OK: "ok",
    CheckStatus.MISSING: "файл отсутствует",
    CheckStatus.SIZE_MISMATCH: "размер не совпал",
    CheckStatus.SHA_MISMATCH: "SHA-256 не совпал",
    CheckStatus.INVALID_PATH: "путь вне каталога данных",
}


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    """Разбирает аргументы командной строки."""
    parser = argparse.ArgumentParser(
        description=(
            "Проверяет наличие и провенанс файлов app/data по каталогу "
            "(размер и SHA-256). Ничего не скачивает и не изменяет."
        )
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="каталог данных (по умолчанию app/data в корне репозитория)",
    )
    parser.add_argument(
        "--aoi",
        default=None,
        help="проверить только один AOI (например, RU_TVER_01)",
    )
    return parser.parse_args(argv)


def _format_size(value: int | None) -> str:
    """Размер в байтах или прочерк, если значение неизвестно."""
    return "—" if value is None else f"{value} Б"


def _format_check(check: FileCheck) -> str:
    """Одна строка с описанием расхождения по файлу."""
    parts = [f"{check.relative_path}: {STATUS_LABELS[check.status]}"]
    if check.status is CheckStatus.MISSING:
        parts.append(f"ожидался размер {_format_size(check.expected_size)}")
    elif check.status is CheckStatus.SIZE_MISMATCH:
        parts.append(
            f"ожидался размер {_format_size(check.expected_size)}, "
            f"фактический — {_format_size(check.actual_size)}"
        )
    elif check.status is CheckStatus.SHA_MISMATCH:
        parts.append(
            f"ожидался SHA-256 {check.expected_sha256}, "
            f"фактический — {check.actual_sha256}"
        )
    return "; ".join(parts)


def _aoi_summary(report: CatalogReport) -> list[str]:
    """Сводка «AOI: ok/всего» по проверенным записям."""
    stats: dict[str, list[int]] = {}
    for check in report.checks:
        key = check.aoi_id or "без AOI"
        ok_count, total = stats.get(key, [0, 0])
        stats[key] = [ok_count + int(check.ok), total + 1]
    return [
        f"  {aoi_id}: {ok_count}/{total} ok"
        for aoi_id, (ok_count, total) in sorted(stats.items())
    ]


def _print_report(report: CatalogReport, data_dir: Path, catalog_path: Path) -> None:
    """Печатает понятный отчёт: итоги, сводку по AOI и список расхождений."""
    print("Проверка данных проекта (только чтение, без загрузки из сети)")
    print(f"Каталог данных: {data_dir}")
    print(f"Каталог файлов: {catalog_path}")
    if report.aoi_id is not None:
        print(f"AOI: {report.aoi_id}")
    print(f"Записей проверено: {report.total}")
    print(f"OK: {report.ok_count}")
    print(f"С расхождениями: {report.failed_count}")

    if report.by_status:
        statuses = ", ".join(
            f"{status}={count}" for status, count in report.by_status.items()
        )
        print(f"Статусы: {statuses}")

    summary = _aoi_summary(report)
    if summary:
        print("По AOI:")
        print("\n".join(summary))

    failures = [check for check in report.checks if not check.ok]
    if failures:
        print("Расхождения:")
        for check in failures:
            print(f"  - {_format_check(check)}")
        print(
            "Провенанс не подтверждён: данные не соответствуют каталогу. "
            "Проверьте копирование файлов в app/data."
        )
    else:
        print(
            "Провенанс подтверждён: все файлы на месте, "
            "размеры и SHA-256 совпадают с каталогом."
        )


def main(argv: Sequence[str] | None = None) -> int:
    """Точка входа скрипта; возвращает код выхода."""
    args = _parse_args(argv)
    data_dir = (
        Path(args.data_dir).expanduser().resolve()
        if args.data_dir is not None
        else DEFAULT_DATA_DIR
    )
    catalog_path = data_dir / CATALOG_FILENAME

    if not catalog_path.is_file():
        print(f"Каталог файлов не найден: {catalog_path}")
        print(
            "Каталог app/data не входит в git: скопируйте данные проекта "
            "в app/data и повторите проверку."
        )
        return 2

    try:
        catalog = load_catalog(catalog_path)
        report = verify_catalog(
            aoi_id=args.aoi,
            catalog=catalog,
            data_dir=data_dir,
        )
    except (OSError, ValueError) as exc:
        print(f"Не удалось прочитать каталог данных: {exc}")
        return 2

    _print_report(report, data_dir, catalog_path)
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

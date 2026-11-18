"""Демо-запуск расчёта базовой линии и потенциальных углеродных единиц.

Скрипт читает таблицу методики из ``app/data/methodology/baseline.csv``
(путь относительно корня репозитория) и печатает отчёт о согласованности
таблицы с формулами и рассчитанные базовые выбросы.

Данные ``app/data`` не входят в git, поэтому на чистом клоне демо не падает:
оно сообщает об отсутствии файла и завершается с кодом 0.
"""

from __future__ import annotations

from pathlib import Path

from scripts.carbon_units import (
    Part,
    baseline_emissions,
    load_baseline_table,
    verify_table,
)

# Путь к таблице методики относительно корня репозитория.
BASELINE_RELPATH = Path("app") / "data" / "methodology" / "baseline.csv"
# Корень репозитория — каталог, в котором лежит этот файл.
REPO_ROOT = Path(__file__).resolve().parent

# Демонстрационные части запроса (площади и годы внутри покрытия таблицы).
DEMO_PARTS = [
    Part("RU_TVER_01", area_ha=40, y_start=2023, y_end=2026),
    Part("RU_VOLOGDA_02", area_ha=60, y_start=2023, y_end=2026),
]


def main() -> int:
    """Печатает проверку таблицы и ``E_base``; без данных — понятное сообщение."""
    baseline_path = REPO_ROOT / BASELINE_RELPATH
    if not baseline_path.is_file():
        print(f"Таблица методики не найдена: {baseline_path}")
        print(
            "Каталог app/data не входит в git. "
            "Положите данные в app/data и повторите запуск "
            "(см. README.md, раздел «Данные»)."
        )
        return 0

    table = load_baseline_table(str(baseline_path))
    print(verify_table(table) or "таблица согласована с формулами")

    e_base = baseline_emissions(DEMO_PARTS, table)
    print(f"E_base, т CO2-экв.: {e_base:.3f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

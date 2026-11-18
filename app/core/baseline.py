"""Тонкая обёртка над scripts/carbon_units: базовая линия и пересчёты.

Пакеты `app` и `scripts` подключены как namespace packages (pythonpath=.),
поэтому реэкспорт не требует установки проекта. Модуль не дублирует логику:
все формулы и загрузка таблицы остаются в scripts/carbon_units.py.
"""

from scripts.carbon_units import (
    BaselineError,
    c_from_biomass,
    e_from_delta_c,
    load_baseline_table,
    series,
    verify_table,
)

__all__ = [
    "BaselineError",
    "c_from_biomass",
    "e_from_delta_c",
    "load_baseline_table",
    "series",
    "verify_table",
]

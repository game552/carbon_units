"""Тонкая обёртка над scripts/carbon_units: базовая линия и пересчёты.

Пакеты `app` и `scripts` подключены как namespace packages (pythonpath=.),
поэтому реэкспорт не требует установки проекта. Модуль не дублирует логику:
все формулы и загрузка таблицы остаются в scripts/carbon_units.py.

Функция :func:`baseline_table_from_rows` собирает ту же таблицу из строк БД
(``repository.load_baseline``), где референсные годы уже разложены по полям.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from scripts.carbon_units import (
    BaselineError,
    BaselineTable,
    Row,
    c_from_biomass,
    e_from_delta_c,
    load_baseline_table,
    series,
    verify_table,
)

# Поля строки БД, без которых таблица базовой линии не собирается.
_REQUIRED_ROW_FIELDS = (
    "year_start",
    "year_end",
    "stock_start_tc_ha",
    "stock_end_tc_ha",
    "rate_tc_ha_yr",
    "reference_mean_start_year",
    "reference_mean_start_tc_ha",
    "reference_mean_end_year",
    "reference_mean_end_tc_ha",
)


def _row_value(row: Mapping[str, Any], name: str, aoi_id: str) -> float:
    """Обязательное числовое поле строки baseline (или ``BaselineError``)."""
    value = row.get(name)
    if value is None:
        raise BaselineError(
            f"в строке baseline AOI {aoi_id!r} отсутствует поле {name!r}"
        )
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise BaselineError(
            f"в строке baseline AOI {aoi_id!r} поле {name!r}={value!r} не число"
        ) from exc


def _row_year(row: Mapping[str, Any], name: str, aoi_id: str) -> int:
    """Обязательный целый год строки baseline (или ``BaselineError``).

    ``float("nan")``/``inf`` и дробные значения не превращаются в год молча.
    """
    value = row.get(name)
    if value is None:
        raise BaselineError(
            f"в строке baseline AOI {aoi_id!r} отсутствует поле {name!r}"
        )
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise BaselineError(
            f"в строке baseline AOI {aoi_id!r} поле {name!r}={value!r} не число"
        ) from exc
    if not number.is_integer():
        raise BaselineError(
            f"в строке baseline AOI {aoi_id!r} поле {name!r}={value!r} "
            "должно быть целым годом"
        )
    return int(number)


def baseline_table_from_rows(rows: Iterable[Mapping[str, Any]]) -> BaselineTable:
    """`BaselineTable` из строк БД (с разложенными референсными годами).

    Строка должна содержать ``aoi_id``, ``pool``, ``year_start``/``year_end``,
    запасы на границах, скорость и референсные средние. Референсные годы
    берутся из полей ``reference_mean_*_year``; все строки обязаны описывать
    один и тот же исторический период, иначе это ошибка данных.
    """
    prepared = list(rows)
    if not prepared:
        raise BaselineError("нет строк базовой линии")

    hist_years: set[int] = set()
    for row in prepared:
        aoi_id = str(row.get("aoi_id") or "").strip()
        if not aoi_id:
            raise BaselineError("в строке baseline отсутствует aoi_id")
        for name in _REQUIRED_ROW_FIELDS:
            if row.get(name) is None:
                raise BaselineError(
                    f"в строке baseline AOI {aoi_id!r} отсутствует поле {name!r}"
                )
        hist_years.add(_row_year(row, "reference_mean_start_year", aoi_id))
        hist_years.add(_row_year(row, "reference_mean_end_year", aoi_id))

    if len(hist_years) != 2:
        raise BaselineError(
            "ожидались ровно два референсных года, получено: "
            + ", ".join(str(year) for year in sorted(hist_years))
        )
    hist_start, hist_end = sorted(hist_years)

    table = BaselineTable(hist_start, hist_end)
    for row in prepared:
        aoi_id = str(row["aoi_id"]).strip()
        row_years = {
            _row_year(row, "reference_mean_start_year", aoi_id),
            _row_year(row, "reference_mean_end_year", aoi_id),
        }
        if row_years != {hist_start, hist_end}:
            raise BaselineError(
                f"в строке baseline AOI {aoi_id!r} референсные годы "
                f"{sorted(row_years)} не совпадают с {hist_start}–{hist_end}"
            )
        hist_start_value = float(
            row["reference_mean_start_tc_ha"]
            if _row_year(row, "reference_mean_start_year", aoi_id) == hist_start
            else row["reference_mean_end_tc_ha"]
        )
        hist_end_value = float(
            row["reference_mean_end_tc_ha"]
            if _row_year(row, "reference_mean_end_year", aoi_id) == hist_end
            else row["reference_mean_start_tc_ha"]
        )
        pool = str(row.get("pool") or "AGB").strip() or "AGB"
        table.add(
            aoi_id,
            pool,
            Row(
                year_start=_row_year(row, "year_start", aoi_id),
                year_end=_row_year(row, "year_end", aoi_id),
                stock_start=_row_value(row, "stock_start_tc_ha", aoi_id),
                stock_end=_row_value(row, "stock_end_tc_ha", aoi_id),
                rate=_row_value(row, "rate_tc_ha_yr", aoi_id),
                hist_start_mean=hist_start_value,
                hist_end_mean=hist_end_value,
            ),
        )
    return table


__all__ = [
    "BaselineError",
    "BaselineTable",
    "Row",
    "baseline_table_from_rows",
    "c_from_biomass",
    "e_from_delta_c",
    "load_baseline_table",
    "series",
    "verify_table",
]

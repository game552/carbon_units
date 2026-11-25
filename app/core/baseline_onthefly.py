"""Базовая линия «на лету» для произвольного полигона (E2b-1).

Модуль строит таблицу базовой линии прямо из локальных растров ESA CCI
Biomass, без обращения к ``baseline.csv`` и без сети. Он **не** подключён к
``calculate()``/``Report``: это самостоятельный слой, повторяющий формулу
таблицы методики:

* ``ref_hist_start``/``ref_hist_end`` — площадно-взвешенное среднее
  ``AGB × CF`` по полигону (:func:`app.core.stock.read_cci_year`);
* ``g = (ref_hist_end - ref_hist_start) / (hist_end - hist_start)``;
* ``c_base(y) = max(0, ref_hist_end + g · (y - hist_end))``;
* строка таблицы ``[y, y+1]``: ``stock_start = c_base(y)``,
  ``stock_end = c_base(y+1)``, ``rate = g``.

Годы (``history_start``/``history_end``/``scenario_end``) берутся из
:class:`app.core.params.MethodologyParams`, а не хардкодятся.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Tuple

from shapely.geometry.base import BaseGeometry

from app.core.params import MethodologyParams
from app.core.stock import read_cci_year
from scripts.carbon_units import BaselineError, BaselineTable, Row, c_base, trend

__all__ = [
    "BaselineError",
    "BaselineMetadata",
    "baseline_table_for_polygon",
    "baseline_table_with_metadata",
    "build_baseline_table",
    "build_metadata",
    "historical_means",
]


@dataclass(frozen=True)
class BaselineMetadata:
    """Метаданные базовой линии «на лету» для одного полигона.

    ``g`` — исторический тренд, т C/га/год; ``clipped_at_zero`` — сработал ли
    ``max(0, …)`` хотя бы в одном году сценария (возможно только при ``g < 0``).
    """

    key: str
    hist_start: int
    hist_end: int
    scenario_end: int
    ref_start: float
    ref_end: float
    g: float
    clipped_at_zero: bool


def _validate_years(hist_start: int, hist_end: int, scenario_end: int) -> None:
    """Проверяет порядок годов: ``hist_start < hist_end <= scenario_end``."""
    if hist_end <= hist_start:
        raise BaselineError(
            f"history_end_year ({hist_end}) должен быть больше "
            f"history_start_year ({hist_start})"
        )
    if scenario_end < hist_end:
        raise BaselineError(
            f"scenario_end_year ({scenario_end}) не может быть раньше "
            f"history_end_year ({hist_end})"
        )


def _validate_means(key: str, ref_start: float, ref_end: float) -> None:
    """Средние запасы должны быть конечными положительными числами."""
    for name, value in (("ref_start", ref_start), ("ref_end", ref_end)):
        if (
            not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value <= 0
        ):
            raise BaselineError(
                f"участок {key!r}: {name}={value!r} должен быть конечным "
                "положительным числом, т C/га"
            )


def historical_means(
    data_dir: str | Path,
    key: str,
    polygon: BaseGeometry,
    *,
    hist_start: int,
    hist_end: int,
    cf: float,
) -> Tuple[float, float]:
    """Площадно-взвешенные исторические средние ``AGB × CF`` по полигону.

    Читает локальные файлы ``{data_dir}/{key}/CCI_Biomass_{год}.tif`` за
    ``hist_start`` и ``hist_end`` через :func:`app.core.stock.read_cci_year`.
    Возвращает ``(ref_start, ref_end)`` в т C/га. Отсутствие файла/пустое
    пересечение — :class:`app.core.stock.StockError`; неконечное или
    неположительное среднее — :class:`BaselineError`.
    """
    if hist_end <= hist_start:
        raise BaselineError(
            f"hist_end ({hist_end}) должен быть больше hist_start ({hist_start})"
        )
    start = read_cci_year(
        key, hist_start, polygon=polygon, data_dir=data_dir, cf=cf
    ).carbon_tc_ha
    end = read_cci_year(
        key, hist_end, polygon=polygon, data_dir=data_dir, cf=cf
    ).carbon_tc_ha
    _validate_means(key, start, end)
    return float(start), float(end)


def build_metadata(
    key: str,
    ref_start: float,
    ref_end: float,
    *,
    hist_start: int,
    hist_end: int,
    scenario_end: int,
) -> BaselineMetadata:
    """Считает ``g`` и ``clipped_at_zero`` по историческим средним."""
    _validate_years(hist_start, hist_end, scenario_end)
    _validate_means(key, ref_start, ref_end)
    g = trend(ref_start, ref_end, hist_start, hist_end)
    clipped = any(
        c_base(ref_end, g, year, hist_end) == 0.0
        for year in range(hist_end, scenario_end + 1)
    )
    return BaselineMetadata(
        key=key,
        hist_start=hist_start,
        hist_end=hist_end,
        scenario_end=scenario_end,
        ref_start=float(ref_start),
        ref_end=float(ref_end),
        g=g,
        clipped_at_zero=clipped,
    )


def build_baseline_table(
    key: str,
    ref_start: float,
    ref_end: float,
    *,
    hist_start: int,
    hist_end: int,
    scenario_end: int,
    pool: str = "AGB",
) -> BaselineTable:
    """Собирает таблицу базовой линии по формуле методики (без растров).

    Строки описывают интервалы ``[y, y+1]`` для ``y`` от ``hist_end`` до
    ``scenario_end - 1``; ``rate`` одинаков для всех строк и равен ``g``.
    """
    _validate_years(hist_start, hist_end, scenario_end)
    _validate_means(key, ref_start, ref_end)
    g = trend(ref_start, ref_end, hist_start, hist_end)

    table = BaselineTable(hist_start, hist_end)
    for year in range(hist_end, scenario_end):
        table.add(
            key,
            pool,
            Row(
                year_start=year,
                year_end=year + 1,
                stock_start=c_base(ref_end, g, year, hist_end),
                stock_end=c_base(ref_end, g, year + 1, hist_end),
                rate=g,
                hist_start_mean=float(ref_start),
                hist_end_mean=float(ref_end),
            ),
        )
    return table


def baseline_table_with_metadata(
    data_dir: str | Path,
    key: str,
    polygon: BaseGeometry,
    params: MethodologyParams,
    *,
    scenario_end: int | None = None,
) -> Tuple[BaselineTable, BaselineMetadata]:
    """Строит таблицу и метаданные «на лету» для произвольного полигона.

    ``cf`` и годы берутся из ``params``; ``scenario_end`` (если задан)
    переопределяет ``params.scenario_end_year``. Растры читаются один раз —
    по одному на каждый исторический год.
    """
    hist_start = int(params.history_start_year)
    hist_end = int(params.history_end_year)
    end = int(params.scenario_end_year if scenario_end is None else scenario_end)

    ref_start, ref_end = historical_means(
        data_dir,
        key,
        polygon,
        hist_start=hist_start,
        hist_end=hist_end,
        cf=params.cf_agb,
    )
    metadata = build_metadata(
        key,
        ref_start,
        ref_end,
        hist_start=hist_start,
        hist_end=hist_end,
        scenario_end=end,
    )
    table = build_baseline_table(
        key,
        ref_start,
        ref_end,
        hist_start=hist_start,
        hist_end=hist_end,
        scenario_end=end,
    )
    return table, metadata


def baseline_table_for_polygon(
    data_dir: str | Path,
    key: str,
    polygon: BaseGeometry,
    params: MethodologyParams,
    *,
    scenario_end: int | None = None,
) -> BaselineTable:
    """Таблица базовой линии «на лету» для произвольного полигона.

    Удобная обёртка над :func:`baseline_table_with_metadata`, когда нужна
    только таблица; метаданные доступны отдельной функцией.
    """
    table, _ = baseline_table_with_metadata(
        data_dir, key, polygon, params, scenario_end=scenario_end
    )
    return table

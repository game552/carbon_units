"""Наблюдаемый запас углерода по ESA CCI Biomass (срез S5).

Модуль чистый: при импорте ничего не читает и не открывает файлов. Все
функции принимают явные пути/полигоны и не обращаются к БД, вебу или сети.

Данные CCI
----------
``app/data/<AOI>/CCI_Biomass_<год>.tif`` — двухканальный GeoTIFF в EPSG:4326:
канал 1 — AGB (т сухого вещества/га), канал 2 — SD той же величины.
Scale/offset равны 1/0, тега NoData нет, поэтому 0 — допустимое значение.

Расчёт
------
* ``c = b · cf`` (по умолчанию ``cf`` из ``Params`` — 0.47), применяется
  только к биомассе CCI, но не к уже углеродным ``baseline_stock_*``;
* площади пикселей внутри полигона берутся из
  :func:`app.core.geometry.pixel_areas_ha`;
* ``A = Σ aᵢ``, ``C = Σ aᵢ·cᵢ``, запас на гектар — ``C / A``;
* ``delta_c_tc = C(t1) − C(t0)``, ``E = −delta_c_tc · 44/12``,
  ``e = E / (A · dt)`` при ``dt = t1 − t0``.

Пиксели вне полигона имеют нулевой вес и в сумму не попадают. Крайние
случаи (пустое пересечение, отсутствующий год, ``A == 0``, ``dt == 0``)
поднимают :class:`StockError` с понятным сообщением, а не ``ZeroDivisionError``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping, Sequence

import numpy as np
import rasterio
from rasterio.windows import Window, from_bounds
from shapely.geometry.base import BaseGeometry

from app.core.geometry import load_polygon, pixel_areas_ha, validate_aoi_id
from scripts.carbon_units import Params, c_from_biomass, e_per_ha_per_year

# Каталог данных по умолчанию: app/core/stock.py -> app/data.
DEFAULT_DATA_DIR = Path(__file__).resolve().parents[1] / "data"
# Файл с полигонами участков.
DEFAULT_AREAS_FILENAME = "areas.geojson"
# Номера каналов CCI: 1 — AGB, 2 — SD.
AGB_BAND = 1
SD_BAND = 2
# Границы наблюдаемого периода по умолчанию (файлы CCI 2019–2024).
DEFAULT_FIRST_YEAR = 2019
DEFAULT_LAST_YEAR = 2024
# Отчётный год совпадает с последним годом наблюдаемого периода.
CURRENT_YEAR = DEFAULT_LAST_YEAR

# Параметры методики по умолчанию — из единого источника в коде.
DEFAULT_CF = Params().cf_agb
DEFAULT_C_TO_CO2 = Params().c_to_co2


class StockError(ValueError):
    """Ошибка наблюдаемых данных CCI: нет года, пустое пересечение, A == 0."""


@dataclass(frozen=True)
class YearlyStock:
    """Площадно взвешенные характеристики CCI за один год.

    ``agb_t_ha`` — средняя биомасса, т сухого вещества/га; ``carbon_tc_ha`` —
    средний запас углерода, т C/га; ``total_tc`` — масса углерода на площади,
    т C; ``sd_*`` — среднее квадратичное отклонение соответствующей величины.
    """

    year: int
    area_ha: float
    agb_t_ha: float
    carbon_tc_ha: float
    sd_agb_t_ha: float
    sd_carbon_tc_ha: float
    total_tc: float


@dataclass(frozen=True)
class StockChange:
    """Изменение запаса и выбросы между двумя годами наблюдений.

    ``delta_c_tc`` — ``C(t1) − C(t0)`` в т C (масса на площади);
    ``emissions_t_co2e`` — ``−delta_c_tc · 44/12``, т CO2-экв.;
    ``e_per_ha_per_year`` — удельные выбросы, т CO2-экв./(га·год), на площади
    ``area_ha`` начального года периода.
    """

    year_start: int
    year_end: int
    dt: int
    area_ha: float
    delta_c_tc: float
    emissions_t_co2e: float
    e_per_ha_per_year: float
    stock_start: YearlyStock
    stock_end: YearlyStock


def _resolve_data_dir(data_dir: str | Path | None) -> Path:
    """Приводит каталог данных к ``Path`` (по умолчанию ``app/data``)."""
    return Path(data_dir) if data_dir is not None else DEFAULT_DATA_DIR


def _resolve_cf(cf: float | None) -> float:
    """Доля углерода в сухой биомассе: явное значение или значение методики."""
    value = DEFAULT_CF if cf is None else float(cf)
    if not math.isfinite(value) or value <= 0:
        raise StockError(f"cf должен быть положительным числом, получено {cf!r}")
    return value


def _validate_aoi_id(aoi_id: str) -> str:
    """Недопустимый AOI в пути — это ``StockError`` (наследник ``ValueError``)."""
    try:
        return validate_aoi_id(aoi_id)
    except ValueError as exc:
        raise StockError(str(exc)) from exc


def cci_path(aoi_id: str, year: int, *, data_dir: str | Path | None = None) -> Path:
    """Путь к файлу CCI Biomass участка за год (существование не проверяется)."""
    aoi_id = _validate_aoi_id(aoi_id)
    return _resolve_data_dir(data_dir) / aoi_id / f"CCI_Biomass_{int(year)}.tif"


def load_aoi_polygon(
    aoi_id: str,
    *,
    data_dir: str | Path | None = None,
    areas_path: str | Path | None = None,
) -> BaseGeometry:
    """Полигон участка из ``areas.geojson`` (поле ``aoi_id``), EPSG:4326."""
    path = (
        Path(areas_path)
        if areas_path is not None
        else _resolve_data_dir(data_dir) / DEFAULT_AREAS_FILENAME
    )
    polygon = load_polygon(path, feature_id=aoi_id)
    if polygon.is_empty:
        raise StockError(f"полигон участка {aoi_id!r} пустой")
    return polygon


def _clipped_window(src: rasterio.DatasetReader, polygon: BaseGeometry) -> Window | None:
    """Окно растра, покрывающее bbox полигона и обрезанное по границам растра.

    Смещения округляются вниз, а концы — вверх, чтобы окно гарантированно
    покрывало весь полигон (частично попавшие в него пиксели входят целиком).
    """
    raw = from_bounds(*polygon.bounds, transform=src.transform)
    row_off = max(0, int(np.floor(raw.row_off)))
    col_off = max(0, int(np.floor(raw.col_off)))
    row_end = min(src.height, int(np.ceil(raw.row_off + raw.height)))
    col_end = min(src.width, int(np.ceil(raw.col_off + raw.width)))
    if row_end <= row_off or col_end <= col_off:
        return None
    return Window(col_off, row_off, col_end - col_off, row_end - row_off)


def _read_band(
    src: rasterio.DatasetReader, band: int, window: Window
) -> np.ndarray:
    """Читает канал окна как float с учётом scale/offset и NoData.

    NoData сравнивается с сырыми значениями (до scale/offset), потому что
    тег относится именно к ним. Ноль — валидное значение: в маску попадает
    только реальный NoData и NaN.
    """
    raw = src.read(band, window=window)
    data = raw.astype(float)
    if src.nodata is not None:
        data = np.where(raw == src.nodata, np.nan, data)
    scale = src.scales[band - 1] if src.scales else 1.0
    offset = src.offsets[band - 1] if src.offsets else 0.0
    return data * scale + offset


def _weighted_mean(values: np.ndarray, weights: np.ndarray) -> float:
    """Среднее по ненулевым весам; NaN при отсутствии валидных пикселей."""
    valid = np.isfinite(values)
    if not valid.any():
        return float("nan")
    return float((weights[valid] * values[valid]).sum() / weights[valid].sum())


def read_cci_year(
    aoi_id: str,
    year: int,
    *,
    polygon: BaseGeometry | None = None,
    data_dir: str | Path | None = None,
    cf: float | None = None,
) -> YearlyStock:
    """Площадно взвешенные AGB и запас углерода участка за год.

    Полигон по умолчанию берётся из ``areas.geojson``. Пиксели вне полигона
    игнорируются, значение AGB=0 считается допустимым. Отсутствие файла,
    пустое пересечение с растром или нулевая площадь — :class:`StockError`.
    """
    cf = _resolve_cf(cf)
    path = cci_path(aoi_id, year, data_dir=data_dir)
    if not path.is_file():
        raise StockError(
            f"нет файла CCI за {int(year)} год для участка {aoi_id!r}: {path}"
        )
    if polygon is None:
        polygon = load_aoi_polygon(aoi_id, data_dir=data_dir)
    if polygon.is_empty:
        raise StockError(f"полигон участка {aoi_id!r} пустой")

    with rasterio.open(path) as src:
        if src.crs is None:
            raise StockError(f"растр {path} без CRS — нельзя сопоставить с полигоном")
        window = _clipped_window(src, polygon)
        if window is None:
            raise StockError(
                f"полигон {aoi_id!r} не пересекается с растром {path}"
            )
        transform = src.window_transform(window)
        shape = (int(window.height), int(window.width))
        agb = _read_band(src, AGB_BAND, window)
        sd = (
            _read_band(src, SD_BAND, window)
            if src.count >= SD_BAND
            else np.full(shape, np.nan)
        )
        raster_crs = src.crs

    areas = pixel_areas_ha(transform, shape, polygon, raster_crs=raster_crs)
    # Пиксели без данных (NaN) и вне полигона имеют нулевой вес.
    areas = np.where(np.isfinite(agb), areas, 0.0)
    total_area = float(areas.sum())
    if total_area <= 0.0:
        raise StockError(
            f"площадь пересечения полигона {aoi_id!r} с растром за {int(year)} год "
            "равна нулю (A == 0)"
        )

    carbon = c_from_biomass(agb, cf)
    total_tc = float((areas * np.nan_to_num(carbon, nan=0.0)).sum())
    sd_agb = _weighted_mean(sd, areas)
    return YearlyStock(
        year=int(year),
        area_ha=total_area,
        agb_t_ha=_weighted_mean(agb, areas),
        carbon_tc_ha=total_tc / total_area,
        sd_agb_t_ha=sd_agb,
        sd_carbon_tc_ha=sd_agb * cf,
        total_tc=total_tc,
    )


def stock_series(
    aoi_id: str,
    years: Iterable[int] | None = None,
    *,
    polygon: BaseGeometry | None = None,
    data_dir: str | Path | None = None,
    cf: float | None = None,
) -> list[YearlyStock]:
    """Годовой ряд наблюдаемых запасов участка (по умолчанию 2019–2024).

    Возвращает список ``YearlyStock``, отсортированный по возрастанию лет.
    Отсутствующий год — :class:`StockError`; повторяющиеся годы запрещены.
    """
    if years is None:
        year_list = list(range(DEFAULT_FIRST_YEAR, DEFAULT_LAST_YEAR + 1))
    else:
        year_list = [int(year) for year in years]
    if not year_list:
        raise StockError("пустой список лет для годового ряда")
    if len(set(year_list)) != len(year_list):
        raise StockError(f"годы годового ряда повторяются: {year_list}")

    if polygon is None:
        polygon = load_aoi_polygon(aoi_id, data_dir=data_dir)
    cf = _resolve_cf(cf)
    return [
        read_cci_year(aoi_id, year, polygon=polygon, data_dir=data_dir, cf=cf)
        for year in sorted(year_list)
    ]


def _index_by_year(
    stocks: Sequence[YearlyStock] | Mapping[int, YearlyStock],
) -> dict[int, YearlyStock]:
    """Индексирует запасы по году, отвергая дубли и пустой набор."""
    items = (
        stocks.values() if isinstance(stocks, Mapping) else stocks
    )
    index: dict[int, YearlyStock] = {}
    for stock in items:
        if stock.year in index:
            raise StockError(f"год {stock.year} встречается в ряду дважды")
        index[stock.year] = stock
    if not index:
        raise StockError("пустой годовой ряд: нечего сравнивать")
    return index


def stock_change(
    stocks: Sequence[YearlyStock] | Mapping[int, YearlyStock],
    year_start: int,
    year_end: int,
    *,
    c_to_co2: float | None = None,
) -> StockChange:
    """Изменение запаса и выбросы между двумя годами ряда.

    ``stocks`` — годовой ряд (список или словарь по годам). Площадь для
    удельных выбросов — площадь начального года периода.
    """
    index = _index_by_year(stocks)
    if year_start not in index:
        raise StockError(f"в годовом ряду нет года {year_start}")
    if year_end not in index:
        raise StockError(f"в годовом ряду нет года {year_end}")

    dt = int(year_end) - int(year_start)
    if dt <= 0:
        raise StockError(
            f"dt = t1 - t0 должен быть больше нуля (t0={year_start}, t1={year_end})"
        )

    start = index[year_start]
    end = index[year_end]
    factor = DEFAULT_C_TO_CO2 if c_to_co2 is None else float(c_to_co2)
    if not math.isfinite(factor) or factor <= 0:
        raise StockError(f"c_to_co2 должен быть положительным числом, получено {c_to_co2!r}")

    delta_c_tc = end.total_tc - start.total_tc
    emissions = -delta_c_tc * factor
    return StockChange(
        year_start=int(year_start),
        year_end=int(year_end),
        dt=dt,
        area_ha=start.area_ha,
        delta_c_tc=delta_c_tc,
        emissions_t_co2e=emissions,
        e_per_ha_per_year=e_per_ha_per_year(emissions, start.area_ha, dt),
        stock_start=start,
        stock_end=end,
    )


def cumulative_change(
    stocks: Sequence[YearlyStock] | Mapping[int, YearlyStock],
    *,
    c_to_co2: float | None = None,
) -> StockChange:
    """Накопленное изменение за весь ряд: от первого года к последнему."""
    index = _index_by_year(stocks)
    years = sorted(index)
    return stock_change(index, years[0], years[-1], c_to_co2=c_to_co2)


def observed_stock_change(
    aoi_id: str,
    year_start: int = DEFAULT_FIRST_YEAR,
    year_end: int = CURRENT_YEAR,
    *,
    polygon: BaseGeometry | None = None,
    data_dir: str | Path | None = None,
    cf: float | None = None,
    c_to_co2: float | None = None,
) -> StockChange:
    """Читает два года CCI и возвращает изменение запаса и выбросы."""
    stocks = stock_series(
        aoi_id,
        [year_start, year_end],
        polygon=polygon,
        data_dir=data_dir,
        cf=cf,
    )
    return stock_change(stocks, year_start, year_end, c_to_co2=c_to_co2)

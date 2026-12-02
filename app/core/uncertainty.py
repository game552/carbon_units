"""Сценарная неопределённость диапазона E (срез S7).

Модуль чистый: при импорте не открывается ни один растр и не выполняется
сетевых вызовов. Все данные читаются только внутри функций по явному пути.

Неопределённость выбросов
-------------------------
Для пары лет ``t0 < t1`` по пикселям CCI Biomass (канал 1 — AGB, канал 2 — SD)
считаются:

* ``c = b · cf``, ``sd_c = sd_b · cf`` — углерод и его SD, т C/га;
* ``sd_diff = sqrt(sd_c0² + sd_c1² − 2·ρ·sd_c0·sd_c1)`` — SD разности на
  пиксель при временной корреляции ``ρ``;
* ``SD(ΔC) = sqrt(Σ (aᵢ·sd_diffᵢ)²)`` с площадью пикселя ``aᵢ``, га;
* ``SD(E) = SD(ΔC) · 44/12``, ``E = −ΔC · 44/12`` — как в
  :mod:`app.core.stock`.

Диапазон: ``L = E − k·SD(E)``, ``U = E + k·SD(E)`` (по умолчанию ``k = 2``).
``ρ = 0`` — консервативное допущение (ошибки лет независимы) и оно же
воспроизводит калибровочный продукт ``CCI_Change_2019_2020.tif`` (полоса
``AGB_difference_SD``). Поэтому по умолчанию ``ρ = 0``; ``ρ = 1`` при равных
SD даёт нулевую ширину. Диапазон — сценарная величина и не заменяет
основной расчёт.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import numpy as np
import rasterio
from rasterio.windows import Window, from_bounds
from shapely.geometry.base import BaseGeometry

from app.core.geometry import pixel_areas_ha_cached, validate_aoi_id
from app.core.stock import (
    AGB_BAND,
    DEFAULT_CF,
    DEFAULT_DATA_DIR,
    SD_BAND,
    cci_path,
    load_aoi_polygon,
)
from scripts.carbon_units import Params

# Параметры сценария по умолчанию.
DEFAULT_RHO = 0.0
DEFAULT_K = 2.0
# Пометка сценарности во всех результатах среза.
SCENARIO_LABEL = "сценарный"
# Единица выбросов.
EMISSIONS_UNIT = "т CO2-экв."


class UncertaintyError(ValueError):
    """Ошибка входных данных сценарной неопределённости."""


# --------------------------------------------------------------------------
# Валидация параметров
# --------------------------------------------------------------------------


def _validate_aoi(aoi_id: str) -> str:
    """Недопустимый AOI в пути — это ``UncertaintyError``."""
    try:
        return validate_aoi_id(aoi_id)
    except ValueError as exc:
        raise UncertaintyError(str(exc)) from exc


def _resolve_rho(rho: float | None) -> float:
    """Временная корреляция ρ должна быть конечной и лежать в [0, 1]."""
    value = DEFAULT_RHO if rho is None else float(rho)
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise UncertaintyError(f"rho должен быть в [0, 1], получено {rho!r}")
    return value


def _resolve_k(k: float | None) -> float:
    """Множитель ширины диапазона должен быть конечным и неотрицательным."""
    value = DEFAULT_K if k is None else float(k)
    if not math.isfinite(value) or value < 0.0:
        raise UncertaintyError(f"k должен быть неотрицательным числом, получено {k!r}")
    return value


def _resolve_cf(cf: float | None) -> float:
    """Доля углерода в сухой биомассе: явное значение или значение методики."""
    value = DEFAULT_CF if cf is None else float(cf)
    if not math.isfinite(value) or value <= 0.0:
        raise UncertaintyError(f"cf должен быть положительным числом, получено {cf!r}")
    return value


def _resolve_c_to_co2(c_to_co2: float | None) -> float:
    """Молярное отношение CO2/C: явное значение или значение методики."""
    value = Params().c_to_co2 if c_to_co2 is None else float(c_to_co2)
    if not math.isfinite(value) or value <= 0.0:
        raise UncertaintyError(
            f"c_to_co2 должен быть положительным числом, получено {c_to_co2!r}"
        )
    return value


# --------------------------------------------------------------------------
# Чтение растров
# --------------------------------------------------------------------------


def _resolve_data_dir(data_dir: str | Path | None) -> Path:
    """Приводит каталог данных к ``Path`` (по умолчанию ``app/data``)."""
    return Path(data_dir) if data_dir is not None else DEFAULT_DATA_DIR


def _clipped_window(
    src: rasterio.DatasetReader, polygon: BaseGeometry
) -> Window | None:
    """Окно растра, покрывающее bbox полигона и обрезанное по его границам.

    Логика совпадает с :mod:`app.core.stock`: смещения округляются вниз, а
    концы — вверх, чтобы частично попавшие в полигон пиксели входили целиком.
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

    NoData сравнивается с сырыми значениями до scale/offset; ноль остаётся
    допустимым значением. Отсутствующий канал — ошибка входных данных:
    молчаливые нули дали бы ложную «нулевую неопределённость».
    """
    if src.count < band:
        raise UncertaintyError(
            f"нет канала {band} в растре {src.name} (каналов: {src.count})"
        )
    raw = src.read(band, window=window)
    data = raw.astype(float)
    if src.nodata is not None:
        data = np.where(raw == src.nodata, np.nan, data)
    scale = src.scales[band - 1] if src.scales else 1.0
    offset = src.offsets[band - 1] if src.offsets else 0.0
    return data * scale + offset


def _same_grid(a: rasterio.DatasetReader, b: rasterio.DatasetReader) -> bool:
    """Совпадают ли сетки двух растров (форма, CRS, аффинное преобразование)."""
    if a.shape != b.shape or a.crs != b.crs:
        return False
    return bool(np.allclose(tuple(a.transform)[:6], tuple(b.transform)[:6], atol=1e-9))


# --------------------------------------------------------------------------
# Диапазон неопределённости E
# --------------------------------------------------------------------------


def uncertainty_range(
    aoi_id: str,
    year_start: int,
    year_end: int,
    rho: float | None = DEFAULT_RHO,
    k: float | None = DEFAULT_K,
    *,
    polygon: BaseGeometry | None = None,
    data_dir: str | Path | None = None,
    cf: float | None = None,
    c_to_co2: float | None = None,
) -> dict[str, Any]:
    """Сценарный диапазон [lower, upper] для выбросов E за пару лет CCI.

    ``mid`` — те же выбросы, что считает :mod:`app.core.stock`
    (``E = −ΔC · 44/12``); ``sd_e`` — модельное SD(E) по пиксельным SD канала
    2. ``rho`` — временная корреляция ошибок лет, ``k`` — множитель ширины.
    Диапазон гарантированно конечен и упорядочен: ``lower <= mid <= upper``.

    Маски пикселей намеренно разной строгости: ``mid`` считается по пикселям
    с валидным AGB обоих лет (как в :mod:`app.core.stock`, чтобы середина
    диапазона совпадала с запасом), а ``sd_e`` — только по тем же пикселям,
    где вдобавок валиден SD обоих лет. Пиксель с валидным AGB, но без SD
    входит в ``mid`` и не входит в ``sd_e``: иначе пропуск SD уменьшал бы
    и измеренное изменение, и неопределённость, а не только SD.
    """
    aoi_id = _validate_aoi(aoi_id)
    year_start, year_end = int(year_start), int(year_end)
    if year_end <= year_start:
        raise UncertaintyError(
            f"year_end должен быть больше year_start "
            f"({year_start} → {year_end})"
        )
    rho = _resolve_rho(rho)
    k = _resolve_k(k)
    cf = _resolve_cf(cf)
    factor = _resolve_c_to_co2(c_to_co2)

    path_start = cci_path(aoi_id, year_start, data_dir=data_dir)
    path_end = cci_path(aoi_id, year_end, data_dir=data_dir)
    for path, year in ((path_start, year_start), (path_end, year_end)):
        if not path.is_file():
            raise UncertaintyError(
                f"нет файла CCI за {year} год для участка {aoi_id!r}: {path}"
            )

    if polygon is None:
        polygon = load_aoi_polygon(aoi_id, data_dir=data_dir)
    if polygon.is_empty:
        raise UncertaintyError(f"полигон участка {aoi_id!r} пустой")

    with rasterio.open(path_start) as src_start, rasterio.open(path_end) as src_end:
        if src_start.crs is None or src_end.crs is None:
            raise UncertaintyError("растр CCI без CRS — нельзя сопоставить с полигоном")
        if not _same_grid(src_start, src_end):
            raise UncertaintyError(
                f"сетки CCI {year_start} и {year_end} не совпадают для {aoi_id!r}"
            )
        window = _clipped_window(src_start, polygon)
        if window is None:
            raise UncertaintyError(
                f"полигон {aoi_id!r} не пересекается с растром CCI"
            )
        transform = src_start.window_transform(window)
        shape = (int(window.height), int(window.width))
        # Нет канала SD — это ошибка, а не нулевая неопределённость.
        for src, year in ((src_start, year_start), (src_end, year_end)):
            if src.count < SD_BAND:
                raise UncertaintyError(
                    f"нет канала SD (полоса {SD_BAND}) в CCI за {year} год "
                    f"для {aoi_id!r}: {src.name} (каналов: {src.count})"
                )
        agb_start = _read_band(src_start, AGB_BAND, window)
        sd_start = _read_band(src_start, SD_BAND, window)
        agb_end = _read_band(src_end, AGB_BAND, window)
        sd_end = _read_band(src_end, SD_BAND, window)
        raster_crs = src_start.crs

    areas = pixel_areas_ha_cached(transform, shape, polygon, raster_crs=raster_crs)
    # Маски разной строгости: mid (—ΔC) — по пикселям с валидным AGB обоих
    # лет (как в app.core.stock), SD — по тем же пикселям с валидным SD.
    agb_valid = np.isfinite(agb_start) & np.isfinite(agb_end)
    sd_valid = agb_valid & np.isfinite(sd_start) & np.isfinite(sd_end)

    # NaN/NoData-пиксели исключаем из сумм целиком: обнуляем и площадь, и
    # значения, иначе 0·NaN даёт NaN и весь расчёт становится нефинитным.
    areas_mid = np.where(agb_valid, areas, 0.0)
    if float(areas_mid.sum()) <= 0.0:
        raise UncertaintyError(
            f"нет валидных пикселей CCI для {aoi_id!r} за {year_start}–{year_end}"
        )

    # Изменение углерода и выбросы — те же формулы, что в app.core.stock.
    delta_c_px = np.where(agb_valid, (agb_end - agb_start) * cf, 0.0)
    delta_c_tc = float((areas_mid * delta_c_px).sum())
    mid = -delta_c_tc * factor

    # SD разности по пикселям с учётом временной корреляции, затем SD(E).
    areas_sd = np.where(sd_valid, areas, 0.0)
    sd_c_start = np.where(sd_valid, sd_start * cf, 0.0)
    sd_c_end = np.where(sd_valid, sd_end * cf, 0.0)
    variance = (
        sd_c_start**2
        + sd_c_end**2
        - 2.0 * rho * sd_c_start * sd_c_end
    )
    # Отрицательная дисперсия возможна только из-за float-шума: обрезаем в ноль.
    sd_diff = np.sqrt(np.clip(variance, 0.0, None))
    sd_delta_c_tc = float(np.sqrt(((areas_sd * sd_diff) ** 2).sum()))
    sd_e = sd_delta_c_tc * factor

    lower = mid - k * sd_e
    upper = mid + k * sd_e
    values = (lower, mid, upper, sd_e)
    if not all(math.isfinite(value) for value in values):
        raise UncertaintyError(
            f"нефинитные значения диапазона для {aoi_id!r}: {values}"
        )
    if not lower <= mid <= upper:
        raise UncertaintyError(
            f"нарушен порядок диапазона для {aoi_id!r}: {lower} <= {mid} <= {upper}"
        )

    return {
        "lower": lower,
        "upper": upper,
        "mid": mid,
        "unit": EMISSIONS_UNIT,
        "label": SCENARIO_LABEL,
        "is_scenario": True,
        "rho": rho,
        "k": k,
        "sd_e": sd_e,
    }



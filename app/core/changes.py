"""Анализ изменений покрова по GFC, MODIS и Sentinel-2 (срез S8).

Модуль чистый: при импорте не открывается ни один растр и не выполняется
сетевых вызовов — все данные читаются только внутри функций по явному
вызову. Внешние зависимости — локальные файлы ``app/data``.

Методика по источникам
----------------------
GFC (Hansen Global Forest Change, ``GFC_2025_v1_13.tif``)
    В трёхполосном растре полоса ``lossyear`` хранит год потери как
    ``год - 2000``. Потери за 2020–2024 — это целые коды 20..24 (0 = нет
    потери). Пиксель учитывается, если его центр лежит внутри полигона;
    площадь пикселя считается как площадь пересечения этого же пикселя с
    полигоном в равновеликой проекции (``geometry.pixel_areas_ha``). Слой
    ``datamask`` (если есть) ограничивает валидную область.

    Единое правило для всех источников: пиксели учитываются по центру;
    площадь (``*_area_ha``) и ``delta_c_tc`` считаются по тому же набору
    пикселей, а площадь — это пересечение этих же пикселей с полигоном,
    поэтому на краю полигона она меньше ``N · S_px``.

MODIS (MCD64A1, ``MCD64A1.*_Burn_Date.tif``)
    Дата горения — день года (0 = не горело). Пиксели перепроецируются в
    сетку AOI только для проверки попадания центра пикселя в полигон
    (обратное преобразование полигона в синусоидальную проекцию растра,
    без ресемплинга значений). Валидность определяется младшими битами 0
    и 1 маски ``QA``: валиден пиксель, у которого оба бита установлены
    (``qa & MODIS_QA_VALID_BITS == MODIS_QA_VALID_BITS``). В предоставленных
    тайлах QA=3, поэтому внутри AOI валидны все пиксели, а счётчики
    совпадают с эталоном ``events.csv`` (60/88 и 88/88). Несколько тайлов
    объединяются по координатам центров пикселей, чтобы не считать
    перекрытия дважды. Погрешность даты берётся из
    ``*_Burn_Date_Uncertainty.tif`` (дни). Площадь выгорания — пересечение
    тех же пикселей (центр внутри AOI) с полигоном.

Sentinel-2 (L2A, ``*_reflectance.tif`` + ``*_SCL.tif``)
    Порядок каналов не угадывается: он читается из описаний полос либо из
    тега ``processing`` (``B02 B03 B04 B8A B11 B12``). Для NBR берутся
    NIR = B8A и SWIR = B12 (в этих файлах именно B8A, а не B08, —
    приведены к сетке SCL 20 м). NBR = (NIR − SWIR) / (NIR + SWIR);
    отрицательная поверхностная отражательная способность после
    атмосферной коррекции обрезается снизу нулём, иначе NBR выходит за
    [−1, 1] и даёт выбросы. dNBR = NBR_before − NBR_after. Маска SCL
    оставляет классы {4, 5, 7} (растительность, не растительность,
    неклассифицированные); вода, тёмные пиксели, тени, облака и снег
    исключаются. Сетка SCL сверяется с reflectance (shape+transform+crs):
    при несовпадении возвращается ``status="grid_mismatch"``, а не
    исключение. Сцена 2021-09-12 (S2B ... 20210912) исключается как
    облачная. Пару сцен можно задавать годом (``int``) или датой:
    выбирается летняя сцена (июнь–сентябрь) с минимальной облачностью,
    для даты — ближайшая. Затронутой считается территория с dNBR ≥ 0.1
    (порог низкой/средней тяжести изменения); порог вынесен в константу.

Оценка ΔC для GeoJSON-фич
-------------------------
Прямого пересчёта «площадь → углерод» в источниках нет, поэтому ΔC
оценивается через запас AGB: для затронутых пикселей берётся средний AGB
из ESA CCI Biomass за год до события, переводится в углерод
(``c_from_biomass``, CF_AGB из методики) и умножается на площадь. Это
верхняя оценка «полной потери»: доля фактически потерянной биомассы не
моделируется (нет данных о степени повреждения для GFC/MODIS). Если CCI
за нужный год нет, ``delta_c_tc`` остаётся числовым (0.0), а причина
указывается в ``evidence``.

CF_AGB — параметр методики: его можно передать явно в каждую функцию
(``cf_agb=...``). Без аргумента берётся значение из ``Params`` по
умолчанию (``CF_AGB``), поэтому поведение по умолчанию не меняется.

Геометрия фич
-------------
``include_geometry=True`` добавляет к каждой фиче GeoJSON-полигон
затронутых пикселей: те же пиксели, что и в счётчиках (GFC — коды
lossyear 20..24; MODIS — валидные по QA с датой горения; Sentinel-2 —
dNBR ≥ порога в маске SCL). Пиксельные четырёхугольники объединяются
(``union_all``) в CRS растра, результат перепроецируется в EPSG:4326 и
пересекается с полигоном запроса. Площадь геометрии сверяется с
``area_ha`` в равновеликой проекции; при расхождении больше
``GEOMETRY_AREA_TOLERANCE``, при числе пикселей больше
``MAX_GEOMETRY_PIXELS`` или при сбое объединения геометрия не выдумывается
(``None`` + причина в ``evidence``).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, fields
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd
import rasterio
import shapely
from pyproj import CRS, Transformer
from rasterio.windows import Window, from_bounds
from shapely.geometry import box
from shapely.geometry.base import BaseGeometry

from app.core.geometry import (
    load_polygon,
    pixel_areas_ha_cached,
    polygon_area_ha,
    validate_aoi_id,
)
from scripts.carbon_units import Params, c_from_biomass

# Каталог данных по умолчанию: app/core/changes.py -> app/data.
DEFAULT_DATA_DIR = Path(__file__).resolve().parents[1] / "data"

# Имена файлов и суффиксы источников.
GFC_FILENAME = "GFC_2025_v1_13.tif"
GFC_LOSS_BAND = "lossyear"
GFC_DATAMASK_BAND = "datamask"
SCENES_FILENAME = "scenes.csv"
AREAS_FILENAME = "areas.geojson"
MODIS_DIRNAME = "MODIS"
MODIS_BURN_SUFFIX = "_Burn_Date.tif"
MODIS_UNCERTAINTY_SUFFIX = "_Burn_Date_Uncertainty.tif"
MODIS_QA_SUFFIX = "_QA.tif"

# Годы потерь GFC по умолчанию (коды lossyear 20..24).
DEFAULT_GFC_YEARS = (2020, 2024)

# Облачная сцена, которую запрещено использовать в паре (Мордовия).
BLOCKED_SCENE_DATES = frozenset({date(2021, 9, 12)})

# Летние месяцы для отбора сцен Sentinel-2.
SENTINEL_SUMMER_MONTHS = (6, 7, 8, 9)

# Классы SCL, которые считаем валидными для NBR: растительность,
# не растительность и неклассифицированные пиксели. Вода, тёмные пиксели,
# тени и облака дают неустойчивый NBR и исключаются.
SCL_VALID_CLASSES = (4, 5, 7)

# Порог dNBR для «затронутой территории» (низкая/средняя тяжесть).
DNBR_AFFECTED_THRESHOLD = 0.1

# Доля углерода в сухой биомассе — из методики (Params.cf_agb).
CF_AGB = Params().cf_agb

# Предел числа пикселей, для которых ещё строим геометрию события: объединение
# сотен тысяч четырёхугольников слишком дорого, а такая фича почти наверняка
# покрывает весь AOI и на карте бесполезна.
MAX_GEOMETRY_PIXELS = 50_000

# Допустимое относительное расхождение площади геометрии и ``area_ha``
# (площадь считается в равновеликой проекции, геометрия — после EPSG:4326).
GEOMETRY_AREA_TOLERANCE = 1e-3

# Биты валидности в QA MODIS: проектное правило по постановке (биты 0 и 1).
# Валиден пиксель, у которого оба младших бита установлены:
# ``qa & MODIS_QA_VALID_BITS == MODIS_QA_VALID_BITS``.
MODIS_QA_VALID_BITS = 0b11

# Напоминание о перекрытии источников: события GFC/MODIS/Sentinel-2 могут
# описывать одну и ту же территорию, поэтому их ΔC нельзя суммировать.
SOURCE_OVERLAP_WARNING = (
    "события разных источников (GFC/MODIS/Sentinel-2) могут перекрываться: "
    "ΔC — верхняя оценка полной потери, вклады источников не суммировать"
)

# Регулярки для разбора метаданных.
_ITEM_PERIOD_RE = re.compile(r"\.A(\d{4})(\d{3})\.")
_BAND_TOKEN_RE = re.compile(r"\bB(?:0[2-4]|8A|8|11|12)\b")
_CCI_YEAR_RE = re.compile(r"^CCI_Biomass_(\d{4})\.tif$")

_NIR_ALIASES = frozenset({"B8A", "B08", "B8"})
_SWIR_ALIASES = frozenset({"B12"})


# --------------------------------------------------------------------------
# Результаты расчётов
# --------------------------------------------------------------------------


@dataclass
class GfcLoss:
    """Итог анализа потерь GFC по полигону AOI."""

    aoi_id: str
    years: tuple[int, int]
    status: str
    loss_pixels: int = 0
    loss_area_ha: float = 0.0
    by_year_pixels: dict[int, int] = field(default_factory=dict)
    by_year_area_ha: dict[int, float] = field(default_factory=dict)
    mean_pixel_area_ha: float = 0.0
    # Центры пикселей потерь в CRS растра — для оценки ΔC, наружу не выводятся.
    centers: tuple[tuple[float, float], ...] = field(
        default_factory=tuple, repr=False, metadata={"internal": True}
    )
    centers_crs: str | None = field(
        default=None, repr=False, metadata={"internal": True}
    )
    # Применённый коэффициент CF_AGB: с ним считаются ΔC по фиче.
    cf_agb: float = field(
        default=CF_AGB, repr=False, metadata={"internal": True}
    )
    # GeoJSON-полигон затронутых пикселей (EPSG:4326) и причина отказа.
    geometry: dict[str, Any] | None = field(
        default=None, repr=False, metadata={"internal": True}
    )
    geometry_reason: str | None = field(
        default=None, repr=False, metadata={"internal": True}
    )
    reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        """Публичные поля результата (без внутренних координат)."""
        return _public_dict(self)


@dataclass
class ModisBurn:
    """Итог анализа выгорания MODIS по полигону AOI."""

    aoi_id: str
    status: str
    pixel_centers_in_aoi: int = 0
    valid_pixel_centers_in_aoi: int = 0
    burned_pixel_centers_in_aoi: int = 0
    burned_area_ha: float = 0.0
    valid_area_ha: float = 0.0
    date_min: date | None = None
    date_max: date | None = None
    uncertainty_days_min: int | None = None
    uncertainty_days_max: int | None = None
    uncertainty_days_mean: float | None = None
    source_items: list[str] = field(default_factory=list)
    # Центры выгоревших пикселей в CRS растра — для оценки ΔC.
    centers: tuple[tuple[float, float], ...] = field(
        default_factory=tuple, repr=False, metadata={"internal": True}
    )
    centers_crs: str | None = field(
        default=None, repr=False, metadata={"internal": True}
    )
    # Применённый коэффициент CF_AGB: с ним считаются ΔC по фиче.
    cf_agb: float = field(
        default=CF_AGB, repr=False, metadata={"internal": True}
    )
    # GeoJSON-полигон выгоревших пикселей (EPSG:4326) и причина отказа.
    geometry: dict[str, Any] | None = field(
        default=None, repr=False, metadata={"internal": True}
    )
    geometry_reason: str | None = field(
        default=None, repr=False, metadata={"internal": True}
    )
    reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        """Публичные поля результата (без внутренних координат)."""
        return _public_dict(self)


@dataclass
class Sentinel2Dnbr:
    """Итог анализа dNBR Sentinel-2 по паре сцен."""

    aoi_id: str
    status: str
    before_item: str | None = None
    after_item: str | None = None
    before_date: date | None = None
    after_date: date | None = None
    band_order: list[str] = field(default_factory=list)
    nir_band: str | None = None
    swir_band: str | None = None
    pixel_centers_in_aoi: int = 0
    valid_pixel_centers_in_aoi: int = 0
    valid_area_ha: float = 0.0
    affected_pixel_centers: int = 0
    affected_area_ha: float = 0.0
    dnbr_min: float | None = None
    dnbr_mean: float | None = None
    dnbr_median: float | None = None
    dnbr_max: float | None = None
    dnbr_std: float | None = None
    affected_threshold: float = DNBR_AFFECTED_THRESHOLD
    # Центры затронутых пикселей в CRS растра — для оценки ΔC.
    centers: tuple[tuple[float, float], ...] = field(
        default_factory=tuple, repr=False, metadata={"internal": True}
    )
    centers_crs: str | None = field(
        default=None, repr=False, metadata={"internal": True}
    )
    # Применённый коэффициент CF_AGB: с ним считаются ΔC по фиче.
    cf_agb: float = field(
        default=CF_AGB, repr=False, metadata={"internal": True}
    )
    # GeoJSON-полигон затронутых пикселей (EPSG:4326) и причина отказа.
    geometry: dict[str, Any] | None = field(
        default=None, repr=False, metadata={"internal": True}
    )
    geometry_reason: str | None = field(
        default=None, repr=False, metadata={"internal": True}
    )
    reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        """Публичные поля результата (без внутренних координат)."""
        return _public_dict(self)


def _public_dict(obj: Any) -> dict[str, Any]:
    """Поля dataclass без помеченных как внутренние."""
    return {
        item.name: getattr(obj, item.name)
        for item in fields(obj)
        if not item.metadata.get("internal")
    }


# --------------------------------------------------------------------------
# Общие помощники
# --------------------------------------------------------------------------


def _resolve_data_dir(data_dir: str | Path | None) -> Path:
    """Каталог данных: переданный или ``app/data`` по умолчанию."""
    return Path(data_dir) if data_dir is not None else DEFAULT_DATA_DIR


def _scene_path(base: Path, value: Any) -> Path:
    """Путь сцены внутри ``base``; абсолютные пути и ``..`` запрещены."""
    raw = Path(str(value))
    if raw.is_absolute():
        raise ValueError(f"путь сцены должен быть относительным: {value!r}")
    resolved = (base / raw).resolve()
    root = base.resolve()
    if resolved != root and root not in resolved.parents:
        raise ValueError(f"путь сцены выходит за каталог данных: {value!r}")
    return resolved


def _project_polygon(
    polygon: BaseGeometry,
    target_crs: CRS | str,
    *,
    source_crs: CRS | str = "EPSG:4326",
) -> BaseGeometry:
    """Перепроецирует полигон из ``source_crs`` в ``target_crs``."""
    source = CRS.from_user_input(source_crs)
    target = CRS.from_user_input(target_crs)
    if source.equals(target):
        return polygon

    transformer = Transformer.from_crs(source, target, always_xy=True)

    def _apply(coords: np.ndarray) -> np.ndarray:
        x, y = transformer.transform(coords[:, 0], coords[:, 1])
        return np.column_stack([x, y])

    return shapely.transform(polygon, _apply)


def _pixel_centers(
    transform: rasterio.Affine, shape: tuple[int, int]
) -> tuple[np.ndarray, np.ndarray]:
    """Координаты центров пикселей растра в его CRS (плоские массивы)."""
    height, width = shape
    rows, cols = np.mgrid[0:height, 0:width]
    xs = (
        transform.c
        + transform.a * (cols + 0.5)
        + transform.b * (rows + 0.5)
    )
    ys = (
        transform.f
        + transform.d * (cols + 0.5)
        + transform.e * (rows + 0.5)
    )
    return xs.ravel(), ys.ravel()


def _centers_inside(polygon: BaseGeometry, transform, shape) -> np.ndarray:
    """Булева маска пикселей, чей центр лежит внутри полигона (в CRS растра)."""
    xs, ys = _pixel_centers(transform, shape)
    return shapely.contains_xy(polygon, xs, ys).reshape(shape)


def _clipped_window(src: rasterio.DatasetReader, polygon_raster: BaseGeometry) -> Window | None:
    """Окно растра по bbox полигона (в CRS растра), обрезанное по границам."""
    raw = from_bounds(*polygon_raster.bounds, transform=src.transform)
    row_off = max(0, int(np.floor(raw.row_off)))
    col_off = max(0, int(np.floor(raw.col_off)))
    row_end = min(src.height, int(np.ceil(raw.row_off + raw.height)))
    col_end = min(src.width, int(np.ceil(raw.col_off + raw.width)))
    if row_end <= row_off or col_end <= col_off:
        return None
    return Window(col_off, row_off, col_end - col_off, row_end - row_off)


def _pixel_key_and_center(
    transform, row: int, col: int
) -> tuple[tuple[int, int], float, float]:
    """Ключ пикселя (мм-точность) и координаты его центра в CRS растра."""
    x = transform.c + transform.a * (col + 0.5) + transform.b * (row + 0.5)
    y = transform.f + transform.d * (col + 0.5) + transform.e * (row + 0.5)
    key = (int(np.rint(float(x) * 1000.0)), int(np.rint(float(y) * 1000.0)))
    return key, float(x), float(y)


def _center_pixel_areas(
    transform,
    shape: tuple[int, int],
    polygon_raster: BaseGeometry,
    raster_crs: CRS | str,
) -> tuple[np.ndarray, np.ndarray]:
    """Площади пикселей с центром внутри полигона и сама маска центров.

    Единое определение для всех источников: пиксель учитывается по центру,
    а его площадь — это площадь пересечения этого же пикселя с полигоном
    (клиппинг по краю). Поэтому суммарная площадь на краю полигона меньше
    ``N · S_px``; пиксели с центром снаружи обнуляются.
    """
    inside = _centers_inside(polygon_raster, transform, shape)
    areas = pixel_areas_ha_cached(transform, shape, polygon_raster, raster_crs=raster_crs)
    return np.where(inside, areas, 0.0), inside


def _resolve_cf_agb(cf_agb: float | None) -> float:
    """CF_AGB из аргумента или значение методики по умолчанию.

    Коэффициент должен быть положительным конечным числом: иначе ΔC теряет
    смысл, поэтому явно заданное некорректное значение — ``ValueError``.
    """
    value = CF_AGB if cf_agb is None else float(cf_agb)
    if not np.isfinite(value) or value <= 0.0:
        raise ValueError(
            f"CF_AGB должен быть положительным числом, получено {cf_agb!r}"
        )
    return value


def _band_index_by_name(src: rasterio.DatasetReader, name: str) -> int | None:
    """Номер полосы по описанию или по имени исходного растра в тегах."""
    for index, description in enumerate(src.descriptions, start=1):
        if description and description.strip().lower() == name.lower():
            return index
    needle = f"_{name.lower()}_"
    for index in src.indexes:
        source_url = str(src.tags(index).get("source_url", "")).lower()
        if needle in source_url:
            return index
    return None


def _doy_to_date(year: int, day_of_year: int) -> date:
    """День года (1..366) в календарную дату."""
    return date(year, 1, 1) + timedelta(days=int(day_of_year) - 1)


def _item_year(item_id: str) -> int | None:
    """Год из идентификатора продукта MODIS/Sentinel (``.A2021213.``)."""
    match = _ITEM_PERIOD_RE.search(item_id)
    if match:
        return int(match.group(1))
    # Некоторые идентификаторы Sentinel содержат год без дня года.
    match = re.search(r"_(\d{4})\d{4}", item_id)
    return int(match.group(1)) if match else None


def _cci_raster(
    aoi_id: str, year: int, data_dir: Path
) -> Path | None:
    """Путь к CCI Biomass за ``year`` или ближайший более ранний год."""
    aoi_id = validate_aoi_id(aoi_id)
    folder = data_dir / aoi_id
    direct = folder / f"CCI_Biomass_{year}.tif"
    if direct.is_file():
        return direct

    candidates: list[tuple[int, Path]] = []
    for path in folder.glob("CCI_Biomass_*.tif"):
        match = _CCI_YEAR_RE.match(path.name)
        if match:
            candidates.append((int(match.group(1)), path))

    earlier = [item for item in candidates if item[0] <= year]
    if earlier:
        return max(earlier, key=lambda item: item[0])[1]
    return None


def _mean_agb_c(
    centers: Sequence[tuple[float, float]],
    centers_crs: str | None,
    cci_path: Path | None,
    cf_agb: float,
) -> tuple[float | None, float | None, str | None]:
    """Средний AGB (т/га) и углерод (т C/га) в точках центров пикселей.

    Возвращает ``(mean_agb, mean_c, cci_year)``. ``None`` в первых двух
    полях означает, что данных CCI нет. ``cf_agb`` — доля углерода в сухой
    биомассе, с ней AGB переводится в углерод.
    """
    if cci_path is None or not centers or centers_crs is None:
        return None, None, None

    points = np.asarray(centers, dtype=float)
    with rasterio.open(cci_path) as src:
        transformer = Transformer.from_crs(
            CRS.from_user_input(centers_crs),
            src.crs,
            always_xy=True,
        )
        xs, ys = transformer.transform(points[:, 0], points[:, 1])
        values = np.array(
            [value[0] for value in src.sample(zip(xs, ys))], dtype=float
        )

    values = values[np.isfinite(values) & (values >= 0)]
    if values.size == 0:
        return None, None, None

    mean_agb = float(values.mean())
    return mean_agb, c_from_biomass(mean_agb, cf_agb), str(cci_path.stem)


# --------------------------------------------------------------------------
# Геометрия затронутых пикселей
# --------------------------------------------------------------------------


def _pixel_quadrilaterals(
    mask: np.ndarray, transform: rasterio.Affine
) -> shapely.Geometry:
    """Четырёхугольники пикселей маски в CRS растра."""
    rows, cols = np.nonzero(mask)
    # Четыре угла пикселя: (0,0), (1,0), (1,1), (0,1) в порядке обхода.
    corner_offsets = ((0, 0), (1, 0), (1, 1), (0, 1))
    xs = np.empty((len(corner_offsets), rows.size))
    ys = np.empty_like(xs)
    for index, (dcol, drow) in enumerate(corner_offsets):
        col = cols + dcol
        row = rows + drow
        xs[index] = transform.c + transform.a * col + transform.b * row
        ys[index] = transform.f + transform.d * col + transform.e * row

    # (4, N, 2) → (N, 4, 2): по одной замкнутой четвёрке на пиксель.
    coords = np.stack([xs, ys], axis=-1).transpose(1, 0, 2)
    return shapely.polygons(coords)


def _polygonal_only(geometry: BaseGeometry) -> BaseGeometry | None:
    """Оставляет от геометрии только полигональные части (или ``None``)."""
    if geometry.is_empty:
        return None
    if geometry.geom_type in ("Polygon", "MultiPolygon"):
        return geometry
    if geometry.geom_type == "GeometryCollection":
        parts = [
            part
            for part in shapely.get_parts(geometry)
            if part.geom_type in ("Polygon", "MultiPolygon")
            and not part.is_empty
        ]
        if not parts:
            return None
        merged = shapely.union_all(parts)
        return merged if not merged.is_empty else None
    return None


def _mask_geometry(
    pieces: Sequence[tuple[np.ndarray, Any, Any]],
    query_polygon: BaseGeometry,
    expected_area_ha: float,
) -> tuple[dict[str, Any] | None, str | None]:
    """GeoJSON-полигон затронутых пикселей (EPSG:4326) и причина отказа.

    ``pieces`` — список ``(маска, transform, crs)``: у MODIS тайлов может
    быть несколько. Пиксельные четырёхугольники объединяются в CRS растра,
    объединение перепроецируется в EPSG:4326 и пересекается с полигоном
    запроса. Геометрия не выдумывается: при превышении
    ``MAX_GEOMETRY_PIXELS``, отсутствии CRS/transform, сбое объединения или
    расхождении площади с ``expected_area_ha`` больше допуска возвращается
    ``None`` и причина отказа.
    """
    total = sum(int(np.count_nonzero(mask)) for mask, _, _ in pieces)
    if total == 0:
        return None, "нет затронутых пикселей: геометрия не строится"
    if total > MAX_GEOMETRY_PIXELS:
        return None, (
            f"затронутых пикселей {total} > {MAX_GEOMETRY_PIXELS}: "
            "геометрия не строится"
        )
    if any(transform is None or crs is None for _, transform, crs in pieces):
        return None, "нет CRS или transform растра: геометрия не строится"

    try:
        merged_parts: list[BaseGeometry] = []
        for mask, transform, crs in pieces:
            if not np.any(mask):
                continue
            union = shapely.union_all(_pixel_quadrilaterals(mask, transform))
            if union.is_empty:
                continue
            merged_parts.append(_project_polygon(union, "EPSG:4326", source_crs=crs))
        if not merged_parts:
            return None, "объединение пикселей пусто: геометрия не строится"
        merged = _polygonal_only(shapely.union_all(merged_parts))
        if merged is None:
            return None, "объединение пикселей не дало полигон: геометрия не строится"
        clipped = _polygonal_only(shapely.intersection(merged, query_polygon))
    except Exception as exc:  # объединение/перепроецирование не должно ронять расчёт
        return None, f"объединение пикселей не удалось: {exc}"

    if clipped is None:
        return None, "геометрия пикселей не пересекает полигон запроса"

    area_ha = polygon_area_ha(clipped)
    if expected_area_ha > 0.0:
        relative = abs(area_ha - expected_area_ha) / expected_area_ha
        if relative > GEOMETRY_AREA_TOLERANCE:
            return None, (
                f"площадь геометрии {area_ha:.4f} га расходится с area_ha "
                f"{expected_area_ha:.4f} га (относительное {relative:.2e} > "
                f"{GEOMETRY_AREA_TOLERANCE:g})"
            )

    return json.loads(shapely.to_geojson(clipped)), None


# --------------------------------------------------------------------------
# GFC
# --------------------------------------------------------------------------


def gfc_loss(
    polygon: BaseGeometry | Mapping[str, Any] | str | Path,
    aoi_id: str,
    years: tuple[int, int] = DEFAULT_GFC_YEARS,
    *,
    data_dir: str | Path | None = None,
    cf_agb: float | None = None,
    include_geometry: bool = False,
) -> GfcLoss:
    """Потери покрова GFC по полигону: пиксели, площадь, разбивка по годам.

    ``years`` — замкнутый диапазон календарных лет; коды ``lossyear``
    вычисляются как ``год - 2000``. Пиксель считается, если его центр
    внутри полигона, а ``loss_area_ha`` — пересечение этих же пикселей с
    полигоном (на краю меньше ``N · S_px``). При отсутствии растра или
    пересечения возвращается понятный ``status`` без исключения.

    ``cf_agb`` — CF_AGB для оценки ΔC по этим пикселям (без аргумента —
    значение методики). ``include_geometry`` добавляет GeoJSON-полигон
    затронутых пикселей в EPSG:4326 (см. ``_mask_geometry``).
    """
    start_year, end_year = int(years[0]), int(years[1])
    if end_year < start_year:
        raise ValueError("end_year не может быть меньше start_year")
    aoi_id = validate_aoi_id(aoi_id)
    cf_agb = _resolve_cf_agb(cf_agb)

    result = GfcLoss(
        aoi_id=aoi_id, years=(start_year, end_year), status="ok", cf_agb=cf_agb
    )
    geometry = load_polygon(polygon)
    raster_path = _resolve_data_dir(data_dir) / aoi_id / GFC_FILENAME
    if not raster_path.is_file():
        result.status = "missing_raster"
        result.reason = f"нет файла {raster_path}"
        return result

    with rasterio.open(raster_path) as src:
        loss_band = _band_index_by_name(src, GFC_LOSS_BAND)
        if loss_band is None:
            result.status = "missing_band"
            result.reason = f"в {raster_path.name} нет полосы {GFC_LOSS_BAND}"
            return result

        crs = src.crs
        polygon_raster = _project_polygon(geometry, crs)
        if not polygon_raster.intersects(box(*src.bounds)):
            result.status = "no_intersection"
            result.reason = "полигон не пересекает растр GFC"
            return result
        window = _clipped_window(src, polygon_raster)
        if window is None:
            result.status = "no_intersection"
            result.reason = "полигон не пересекает растр GFC"
            return result

        transform = src.window_transform(window)
        shape = (int(window.height), int(window.width))
        lossyear = src.read(loss_band, window=window)
        datamask_band = _band_index_by_name(src, GFC_DATAMASK_BAND)
        if datamask_band is not None:
            valid = src.read(datamask_band, window=window) == 1
        else:
            valid = np.ones(shape, dtype=bool)

    areas, inside = _center_pixel_areas(transform, shape, polygon_raster, crs)
    if not inside.any():
        result.status = "no_intersection"
        result.reason = "в полигоне нет центров пикселей GFC"
        return result

    codes = {year: year - 2000 for year in range(start_year, end_year + 1)}

    by_year_pixels: dict[int, int] = {}
    by_year_area: dict[int, float] = {}
    loss_mask = np.zeros(shape, dtype=bool)
    for year, code in codes.items():
        mask = inside & valid & (lossyear == code)
        loss_mask |= mask
        by_year_pixels[year] = int(np.count_nonzero(mask))
        by_year_area[year] = float(areas[mask].sum())

    xs, ys = _pixel_centers(transform, shape)
    centers = tuple(
        zip(xs.reshape(shape)[loss_mask].tolist(), ys.reshape(shape)[loss_mask].tolist())
    )

    result.loss_pixels = int(np.count_nonzero(loss_mask))
    result.loss_area_ha = float(areas[loss_mask].sum())
    result.by_year_pixels = by_year_pixels
    result.by_year_area_ha = by_year_area
    result.mean_pixel_area_ha = float(areas[inside].mean())
    result.centers = centers
    result.centers_crs = crs.to_wkt()
    if include_geometry:
        result.geometry, result.geometry_reason = _mask_geometry(
            [(loss_mask, transform, crs)], geometry, result.loss_area_ha
        )
    return result


# --------------------------------------------------------------------------
# MODIS
# --------------------------------------------------------------------------


def _modis_qa_valid(qa: np.ndarray) -> np.ndarray:
    """Валидность по битам 0 и 1 маски QA (оба бита установлены)."""
    return (qa.astype(np.uint8) & MODIS_QA_VALID_BITS) == MODIS_QA_VALID_BITS


def modis_burn(
    polygon: BaseGeometry | Mapping[str, Any] | str | Path,
    aoi_id: str,
    *,
    data_dir: str | Path | None = None,
    cf_agb: float | None = None,
    include_geometry: bool = False,
) -> ModisBurn:
    """Выгорание MODIS MCD64A1: валидные пиксели, даты, погрешность, площади.

    Все тайлы AOI объединяются по координатам центров пикселей: повторное
    попадание в перекрытие тайлов не увеличивает счётчик. Пиксель учитывается
    по центру, а ``burned_area_ha`` — пересечение этих же пикселей с
    полигоном (на краю меньше ``N · S_px``). Сетки ``Burn_Date``, ``QA`` и
    ``Uncertainty`` сверяются (shape+transform+crs): при несовпадении
    возвращается ``status="grid_mismatch"`` без исключения. Отсутствие
    каталога/тайлов или пересечения возвращает ``status`` без исключения.

    ``cf_agb`` — CF_AGB для оценки ΔC по выгоревшим пикселям (без аргумента —
    значение методики). ``include_geometry`` добавляет GeoJSON-полигон
    выгоревших пикселей в EPSG:4326 (см. ``_mask_geometry``).
    """
    aoi_id = validate_aoi_id(aoi_id)
    cf_agb = _resolve_cf_agb(cf_agb)
    result = ModisBurn(aoi_id=aoi_id, status="ok", cf_agb=cf_agb)
    modis_dir = _resolve_data_dir(data_dir) / aoi_id / MODIS_DIRNAME
    burn_files = sorted(modis_dir.glob(f"*{MODIS_BURN_SUFFIX}"))
    if not burn_files:
        result.status = "no_scene"
        result.reason = f"нет файлов MODIS Burn_Date в {modis_dir}"
        return result

    geometry = load_polygon(polygon)

    inside_keys: set[tuple[int, int]] = set()
    valid_keys: set[tuple[int, int]] = set()
    area_by_key: dict[tuple[int, int], float] = {}
    burned: dict[tuple[int, int], dict[str, Any]] = {}
    centers_crs: str | None = None
    item_ids: list[str] = []
    # Маски выгоревших пикселей по тайлам — для геометрии события.
    geometry_pieces: list[tuple[np.ndarray, Any, Any]] = []

    skipped: list[str] = []
    for burn_path in burn_files:
        base = burn_path.name[: -len(MODIS_BURN_SUFFIX)]
        uncertainty_path = burn_path.with_name(base + MODIS_UNCERTAINTY_SUFFIX)
        qa_path = burn_path.with_name(base + MODIS_QA_SUFFIX)
        if not uncertainty_path.is_file() or not qa_path.is_file():
            skipped.append(base)
            continue

        with rasterio.open(burn_path) as src:
            burn_date = src.read(1)
            transform, shape, crs = src.transform, src.shape, src.crs
            item_id = str(src.tags().get("item_id") or base)
            polygon_raster = _project_polygon(geometry, crs)
            if not polygon_raster.intersects(box(*src.bounds)):
                continue
            with rasterio.open(uncertainty_path) as unc_src:
                if not _grid_matches(
                    unc_src, transform=transform, shape=shape, crs=crs
                ):
                    result.status = "grid_mismatch"
                    result.reason = (
                        "Uncertainty не совпадает по сетке с Burn_Date: "
                        f"{uncertainty_path.name}"
                    )
                    return result
                uncertainty = unc_src.read(1)
            with rasterio.open(qa_path) as qa_src:
                if not _grid_matches(
                    qa_src, transform=transform, shape=shape, crs=crs
                ):
                    result.status = "grid_mismatch"
                    result.reason = (
                        "QA не совпадает по сетке с Burn_Date: "
                        f"{qa_path.name}"
                    )
                    return result
                qa = qa_src.read(1)

        item_ids.append(item_id)
        centers_crs = crs.to_wkt()

        areas, inside = _center_pixel_areas(transform, shape, polygon_raster, crs)
        if not inside.any():
            continue

        valid = inside & _modis_qa_valid(qa)
        burned_mask = valid & (burn_date > 0)
        if include_geometry and np.any(burned_mask):
            geometry_pieces.append((burned_mask, transform, crs))

        year = _item_year(item_id)
        for row, col in zip(*np.nonzero(inside)):
            key, _, _ = _pixel_key_and_center(transform, row, col)
            inside_keys.add(key)
            area_by_key.setdefault(key, float(areas[row, col]))

        for row, col in zip(*np.nonzero(valid)):
            key, _, _ = _pixel_key_and_center(transform, row, col)
            valid_keys.add(key)

        for row, col in zip(*np.nonzero(burned_mask)):
            key, x, y = _pixel_key_and_center(transform, row, col)
            if key in burned:
                continue
            day_of_year = int(burn_date[row, col])
            if year is None:
                continue
            burned[key] = {
                "date": _doy_to_date(year, day_of_year),
                "uncertainty": int(uncertainty[row, col]),
                "area_ha": float(areas[row, col]),
                "x": x,
                "y": y,
            }

    if not inside_keys:
        if skipped and not item_ids:
            result.status = "missing_qa"
            result.reason = "у тайлов MODIS нет QA/Uncertainty: " + ", ".join(skipped)
        else:
            result.status = "no_intersection"
            result.reason = "в полигоне нет центров пикселей MODIS"
        result.source_items = sorted(item_ids)
        return result

    result.pixel_centers_in_aoi = len(inside_keys)
    result.valid_pixel_centers_in_aoi = len(valid_keys)
    result.valid_area_ha = float(sum(area_by_key[key] for key in valid_keys))
    result.burned_pixel_centers_in_aoi = len(burned)

    if burned:
        dates = [entry["date"] for entry in burned.values()]
        uncertainties = [entry["uncertainty"] for entry in burned.values()]
        result.date_min = min(dates)
        result.date_max = max(dates)
        result.uncertainty_days_min = int(min(uncertainties))
        result.uncertainty_days_max = int(max(uncertainties))
        result.uncertainty_days_mean = float(np.mean(uncertainties))
        result.burned_area_ha = float(
            sum(entry["area_ha"] for entry in burned.values())
        )
        result.centers = tuple(
            (entry["x"], entry["y"]) for entry in burned.values()
        )

    result.centers_crs = centers_crs
    result.source_items = sorted(item_ids)
    if include_geometry:
        result.geometry, result.geometry_reason = _mask_geometry(
            geometry_pieces, geometry, result.burned_area_ha
        )
    return result


# --------------------------------------------------------------------------
# Sentinel-2
# --------------------------------------------------------------------------


def _load_scenes(data_dir: Path, scenes_path: str | Path | None) -> pd.DataFrame:
    """Читает ``scenes.csv`` и приводит дату к UTC."""
    path = Path(scenes_path) if scenes_path is not None else data_dir / SCENES_FILENAME
    table = pd.read_csv(path, encoding="utf-8-sig")
    required = {
        "aoi_id",
        "item_id",
        "datetime_utc",
        "reflectance_path",
        "scl_path",
    }
    missing = sorted(required.difference(table.columns))
    if missing:
        raise ValueError(f"в {path} нет обязательных колонок: {missing}")

    table = table.copy()
    table["datetime_utc"] = pd.to_datetime(table["datetime_utc"], utc=True)
    return table


def _spec_to_date(spec: int | date | datetime | str) -> date | None:
    """Нормализует год/дату/строку к дате (для выбора ближайшей сцены)."""
    if isinstance(spec, int) and not isinstance(spec, bool):
        return None
    if isinstance(spec, datetime):
        return spec.date()
    if isinstance(spec, date):
        return spec
    if isinstance(spec, str):
        return date.fromisoformat(spec.strip())
    raise TypeError(f"ожидался год, дата или ISO-строка, получено {type(spec)!r}")


def _cloud_percent(row: Mapping[str, Any]) -> float:
    """Облачность сцены в процентах; NaN трактуется как «очень много»."""
    value = row.get("source_scene_cloud_percent")
    try:
        cloud = float(value)
    except (TypeError, ValueError):
        return float("inf")
    return cloud if np.isfinite(cloud) else float("inf")


def _select_scene(
    scenes: pd.DataFrame,
    aoi_id: str,
    spec: int | date | datetime | str,
) -> Mapping[str, Any] | None:
    """Выбирает летнюю сцену AOI по году или ближайшую к дате.

    Облачная сцена из ``BLOCKED_SCENE_DATES`` исключается до выбора.
    При равенстве облачности берётся более ранняя сцена.
    """
    subset = scenes[scenes["aoi_id"] == aoi_id]
    if subset.empty:
        return None

    subset = subset[subset["datetime_utc"].dt.month.isin(SENTINEL_SUMMER_MONTHS)]
    subset = subset[~subset["datetime_utc"].dt.date.isin(BLOCKED_SCENE_DATES)]
    if subset.empty:
        return None

    target = _spec_to_date(spec)
    if target is None:
        candidate = subset[subset["datetime_utc"].dt.year == int(spec)]
        if candidate.empty:
            return None
        ordered = sorted(
            candidate.to_dict("records"),
            key=lambda row: (_cloud_percent(row), row["datetime_utc"]),
        )
        return ordered[0]

    candidate = subset[subset["datetime_utc"].dt.date == target]
    if candidate.empty:
        candidate = subset[subset["datetime_utc"].dt.year == target.year]
    if candidate.empty:
        return None

    ordered = sorted(
        candidate.to_dict("records"),
        key=lambda row: (
            abs((row["datetime_utc"].date() - target).days),
            _cloud_percent(row),
            row["datetime_utc"],
        ),
    )
    return ordered[0]


def _sentinel_band_order(src: rasterio.DatasetReader) -> list[str]:
    """Порядок каналов Sentinel-2 из описаний полос или тега ``processing``."""
    descriptions = [
        (description or "").strip().upper() for description in src.descriptions
    ]
    if descriptions and all(descriptions) and len(descriptions) == src.count:
        return descriptions

    tokens = [token.upper() for token in _BAND_TOKEN_RE.findall(
        str(src.tags().get("processing", ""))
    )]
    if len(tokens) == src.count:
        return tokens
    return []


def _band_position(order: Sequence[str], aliases: set[str]) -> int | None:
    """Индекс (с нуля) первого канала из набора псевдонимов."""
    for index, name in enumerate(order):
        if name in aliases:
            return index
    return None


def _nbr(nir: np.ndarray, swir: np.ndarray) -> np.ndarray:
    """NBR = (NIR − SWIR) / (NIR + SWIR) с обрезкой отрицательных значений.

    Отрицательная поверхностная отражательная способность после атмосферной
    коррекции — артефакт, но именно она уводит NBR за пределы [−1, 1] и
    даёт выбросы в статистике. Поэтому обе полосы обрезаются снизу нулём.
    Пиксели с нулевой суммой (оба канала ≤ 0) дают NaN и исключаются.
    """
    nir = np.clip(np.asarray(nir, dtype=float), 0.0, None)
    swir = np.clip(np.asarray(swir, dtype=float), 0.0, None)
    denominator = nir + swir
    with np.errstate(divide="ignore", invalid="ignore"):
        values = (nir - swir) / denominator
    values = np.asarray(values, dtype=float)
    values[denominator <= 0.0] = np.nan
    return values


def _grid_matches(
    src: rasterio.DatasetReader, *, transform, shape, crs
) -> bool:
    """Совпадает ли сетка растра ``src`` с эталонными transform/shape/crs."""
    if src.shape != shape or src.crs != crs:
        return False
    return bool(
        np.allclose(
            tuple(src.transform)[:6],
            tuple(transform)[:6],
            rtol=0.0,
            atol=1e-6,
        )
    )


def _same_grid(a: rasterio.DatasetReader, b: rasterio.DatasetReader) -> bool:
    """Совпадают ли сетки двух растров (форма, трансформ, CRS)."""
    return _grid_matches(b, transform=a.transform, shape=a.shape, crs=a.crs)


def _dnbr_statistics(values: np.ndarray) -> dict[str, float]:
    """Основные статистики конечных значений dNBR."""
    return {
        "dnbr_min": float(np.min(values)),
        "dnbr_mean": float(np.mean(values)),
        "dnbr_median": float(np.median(values)),
        "dnbr_max": float(np.max(values)),
        "dnbr_std": float(np.std(values)),
    }


def sentinel2_dnbr(
    aoi_id: str,
    before: int | date | datetime | str,
    after: int | date | datetime | str,
    *,
    polygon: BaseGeometry | Mapping[str, Any] | str | Path | None = None,
    data_dir: str | Path | None = None,
    scenes_path: str | Path | None = None,
    areas_path: str | Path | None = None,
    cf_agb: float | None = None,
    include_geometry: bool = False,
) -> Sentinel2Dnbr:
    """dNBR по паре сцен Sentinel-2 с маской SCL.

    ``before``/``after`` — год или дата; облачная сцена 2021-09-12
    исключается. Полигон по умолчанию берётся из ``areas.geojson`` по
    ``aoi_id``. Возвращает площадь затронутой территории (dNBR ≥ порога)
    и статистику dNBR; при отсутствии пары сцен или валидных пикселей —
    ``status`` без исключения. Сетка SCL сверяется с reflectance
    (shape+transform+crs); несовпадение даёт ``status="grid_mismatch"``.
    Пиксели учитываются по центру, а ``affected_area_ha`` — пересечение
    этих же пикселей с полигоном (на краю меньше ``N · S_px``).

    ``cf_agb`` — CF_AGB для оценки ΔC по затронутым пикселям (без аргумента
    — значение методики). ``include_geometry`` добавляет GeoJSON-полигон
    затронутых пикселей в EPSG:4326 (см. ``_mask_geometry``).
    """
    aoi_id = validate_aoi_id(aoi_id)
    cf_agb = _resolve_cf_agb(cf_agb)
    data_path = _resolve_data_dir(data_dir)
    result = Sentinel2Dnbr(aoi_id=aoi_id, status="ok", cf_agb=cf_agb)

    if polygon is None:
        geometry = _aoi_polygon(aoi_id, data_path, areas_path)
        if geometry is None:
            result.status = "no_polygon"
            result.reason = f"в {AREAS_FILENAME} нет AOI {aoi_id!r}"
            return result
    else:
        geometry = load_polygon(polygon)

    try:
        scenes = _load_scenes(data_path, scenes_path)
    except FileNotFoundError:
        result.status = "missing_scenes"
        result.reason = "нет таблицы scenes.csv"
        return result

    before_row = _select_scene(scenes, aoi_id, before)
    after_row = _select_scene(scenes, aoi_id, after)
    if before_row is None or after_row is None:
        result.status = "no_scene"
        missing = [
            str(role)
            for role, row in (("before", before_row), ("after", after_row))
            if row is None
        ]
        result.reason = "нет подходящей сцены Sentinel-2: " + ", ".join(missing)
        return result

    result.before_item = str(before_row["item_id"])
    result.after_item = str(after_row["item_id"])
    result.before_date = before_row["datetime_utc"].date()
    result.after_date = after_row["datetime_utc"].date()

    if result.before_item == result.after_item:
        result.status = "same_scene"
        result.reason = "для before и after выбрана одна и та же сцена"
        return result

    try:
        reflectance_before = _scene_path(data_path, before_row["reflectance_path"])
        scl_before_path = _scene_path(data_path, before_row["scl_path"])
        reflectance_after = _scene_path(data_path, after_row["reflectance_path"])
        scl_after_path = _scene_path(data_path, after_row["scl_path"])
    except ValueError as exc:
        result.status = "invalid_scene_path"
        result.reason = str(exc)
        return result
    for path in (
        reflectance_before,
        scl_before_path,
        reflectance_after,
        scl_after_path,
    ):
        if not path.is_file():
            result.status = "missing_scene_file"
            result.reason = f"нет файла сцены {path}"
            return result

    with rasterio.open(reflectance_before) as src_before, rasterio.open(
        reflectance_after
    ) as src_after:
        if not _same_grid(src_before, src_after):
            result.status = "grid_mismatch"
            result.reason = "сцены before/after лежат в разных сетках"
            return result

        order_before = _sentinel_band_order(src_before)
        order_after = _sentinel_band_order(src_after)
        if not order_before or not order_after:
            result.status = "band_order_unknown"
            result.reason = "не удалось определить порядок каналов по метаданным"
            return result
        if order_before != order_after:
            result.status = "band_mismatch"
            result.reason = "порядок каналов before и after различается"
            return result

        nir_index = _band_position(order_before, _NIR_ALIASES)
        swir_index = _band_position(order_before, _SWIR_ALIASES)
        if nir_index is None or swir_index is None:
            result.status = "band_order_unknown"
            result.reason = f"в порядке каналов нет NIR/SWIR: {order_before}"
            return result

        transform, shape, crs = (
            src_before.transform,
            src_before.shape,
            src_before.crs,
        )
        nbr_before = _nbr(
            src_before.read(nir_index + 1).astype(float),
            src_before.read(swir_index + 1).astype(float),
        )
        nbr_after = _nbr(
            src_after.read(nir_index + 1).astype(float),
            src_after.read(swir_index + 1).astype(float),
        )

    with rasterio.open(scl_before_path) as scl_before_src, rasterio.open(
        scl_after_path
    ) as scl_after_src:
        if not _grid_matches(
            scl_before_src, transform=transform, shape=shape, crs=crs
        ):
            result.status = "grid_mismatch"
            result.reason = (
                "SCL before не совпадает по сетке с reflectance: "
                f"{scl_before_path.name}"
            )
            return result
        if not _grid_matches(
            scl_after_src, transform=transform, shape=shape, crs=crs
        ):
            result.status = "grid_mismatch"
            result.reason = (
                "SCL after не совпадает по сетке с reflectance: "
                f"{scl_after_path.name}"
            )
            return result
        scl_before = scl_before_src.read(1)
        scl_after = scl_after_src.read(1)

    result.band_order = list(order_before)
    result.nir_band = order_before[nir_index]
    result.swir_band = order_before[swir_index]

    polygon_raster = _project_polygon(geometry, crs)
    with rasterio.open(reflectance_before) as src:
        if not polygon_raster.intersects(box(*src.bounds)):
            result.status = "no_intersection"
            result.reason = "полигон не пересекает сцену Sentinel-2"
            return result

    areas, inside = _center_pixel_areas(transform, shape, polygon_raster, crs)
    if not inside.any():
        result.status = "no_intersection"
        result.reason = "в полигоне нет центров пикселей Sentinel-2"
        return result

    valid_scl = np.isin(scl_before, SCL_VALID_CLASSES) & np.isin(
        scl_after, SCL_VALID_CLASSES
    )
    valid = inside & valid_scl & np.isfinite(nbr_before) & np.isfinite(nbr_after)
    result.pixel_centers_in_aoi = int(np.count_nonzero(inside))
    result.valid_pixel_centers_in_aoi = int(np.count_nonzero(valid))
    if not valid.any():
        result.status = "no_valid_pixels"
        result.reason = "после маски SCL не осталось валидных пикселей"
        return result

    dnbr = nbr_before - nbr_after
    dnbr_valid = dnbr[valid]

    affected = valid & (dnbr >= DNBR_AFFECTED_THRESHOLD)
    result.valid_area_ha = float(areas[valid].sum())
    result.affected_pixel_centers = int(np.count_nonzero(affected))
    result.affected_area_ha = float(areas[affected].sum())
    for name, value in _dnbr_statistics(dnbr_valid).items():
        setattr(result, name, value)

    xs, ys = _pixel_centers(transform, shape)
    xs_grid = xs.reshape(shape)
    ys_grid = ys.reshape(shape)
    result.centers = tuple(
        zip(xs_grid[affected].tolist(), ys_grid[affected].tolist())
    )
    result.centers_crs = crs.to_wkt()
    if include_geometry:
        result.geometry, result.geometry_reason = _mask_geometry(
            [(affected, transform, crs)], geometry, result.affected_area_ha
        )
    return result


def _aoi_polygon(
    aoi_id: str,
    data_dir: Path,
    areas_path: str | Path | None,
) -> BaseGeometry | None:
    """Полигон AOI из ``areas.geojson`` или ``None``, если его нет."""
    path = Path(areas_path) if areas_path is not None else data_dir / AREAS_FILENAME
    try:
        return load_polygon(path, feature_id=aoi_id)
    except (FileNotFoundError, KeyError, ValueError):
        return None


# --------------------------------------------------------------------------
# GeoJSON-фичи изменений
# --------------------------------------------------------------------------


def changes_features(
    aoi_id: str | BaseGeometry | Mapping[str, Any],
    polygon: BaseGeometry | Mapping[str, Any] | str | Path | None = None,
    *,
    years: tuple[int, int] = DEFAULT_GFC_YEARS,
    before: int | date | datetime | str | None = None,
    after: int | date | datetime | str | None = None,
    total_delta_c_tc: float | None = None,
    data_dir: str | Path | None = None,
    scenes_path: str | Path | None = None,
    areas_path: str | Path | None = None,
    cf_agb: float | None = None,
    include_geometry: bool = False,
) -> list[dict[str, Any]]:
    """Список GeoJSON Feature по изменениям AOI.

    Аргументы можно передавать как ``(aoi_id, polygon)`` или, для
    единообразия с растровыми функциями, как ``(polygon, aoi_id)``.

    Каждый элемент — GeoJSON ``Feature``: ``geometry`` (полигон затронутых
    пикселей или ``None``) и ``properties`` строго под контракт
    ``ChangeProperties``: ``area_ha``, ``date_min``, ``date_max``,
    ``delta_c_tc``, ``share_of_total``, ``cause_status``, ``evidence``.

    ``cause_status="confirmed"`` ставится только при прямом подтверждении:
    для MODIS — по дате горения и валидному QA, для GFC — когда год потери
    совпадает с годом подтверждённого пожара MODIS. Для dNBR Sentinel-2
    причина не устанавливается (``not_established``): он показывает
    тяжесть изменения, но не причину.

    ``share_of_total`` — вклад в общий ΔC: при заданном
    ``total_delta_c_tc`` нормируется на него, иначе — на сумму модулей
    вкладов всех фич. Сумма shares никогда не превышает 1: если вклады
    источников перекрываются и их сумма больше ``|total_delta_c_tc|``,
    они масштабируются вниз. Без ``total_delta_c_tc`` сумма ``|ΔC|`` —
    верхняя оценка полной потери (события источников могут перекрываться),
    поэтому в ``evidence`` каждой фичи добавлено предупреждение.
    ``delta_c_tc`` отрицателен (потеря углерода).

    ``cf_agb`` — CF_AGB для всех оценок ΔC (без аргумента — значение
    методики). ``include_geometry`` включает в фичи геометрию затронутых
    пикселей; при отказе от построения причина уходит в ``evidence``.
    """
    # Поддержка обоих порядков: (aoi_id, polygon) и (polygon, aoi_id).
    if not isinstance(aoi_id, str):
        if not isinstance(polygon, str):
            raise TypeError(
                "ожидался порядок (aoi_id, polygon) или (polygon, aoi_id)"
            )
        aoi_id, polygon = polygon, aoi_id

    cf_agb = _resolve_cf_agb(cf_agb)

    data_path = _resolve_data_dir(data_dir)
    if polygon is None:
        geometry = _aoi_polygon(aoi_id, data_path, areas_path)
        if geometry is None:
            return []
    else:
        geometry = load_polygon(polygon)

    gfc = gfc_loss(
        geometry,
        aoi_id,
        years,
        data_dir=data_path,
        cf_agb=cf_agb,
        include_geometry=include_geometry,
    )
    modis = modis_burn(
        geometry,
        aoi_id,
        data_dir=data_path,
        cf_agb=cf_agb,
        include_geometry=include_geometry,
    )

    if before is None:
        before = int(years[0]) - 1
    if after is None:
        after = (
            modis.date_min.year + 1
            if modis.date_min is not None
            else min(int(years[1]), 2022)
        )
    sentinel = sentinel2_dnbr(
        aoi_id,
        before,
        after,
        polygon=geometry,
        data_dir=data_path,
        scenes_path=scenes_path,
        areas_path=areas_path,
        cf_agb=cf_agb,
        include_geometry=include_geometry,
    )

    features: list[dict[str, Any]] = []

    # --- GFC -------------------------------------------------------------
    gfc_years = sorted(
        year for year, count in gfc.by_year_pixels.items() if count > 0
    )
    if gfc.loss_pixels > 0 and gfc_years:
        cci_year = gfc_years[0] - 1
        cci_path = _cci_raster(aoi_id, cci_year, data_path)
        mean_agb, mean_c, cci_name = _mean_agb_c(
            gfc.centers, gfc.centers_crs, cci_path, gfc.cf_agb
        )
        delta = -(mean_c * gfc.loss_area_ha) if mean_c is not None else 0.0

        fire_years = (
            {modis.date_min.year} if modis.date_min is not None else set()
        )
        confirmed = bool(fire_years.intersection(gfc_years))
        evidence = [
            f"GFC lossyear {gfc.years[0]}–{gfc.years[1]}: "
            f"{gfc.loss_pixels} пикселей потерь на {gfc.loss_area_ha:.2f} га",
            "разбивка по годам (пиксели): "
            + ", ".join(f"{year}: {count}" for year, count in gfc.by_year_pixels.items()),
        ]
        evidence.append(
            _delta_evidence(mean_agb, mean_c, cci_name, gfc.loss_area_ha, gfc.cf_agb)
        )
        if include_geometry and gfc.geometry is None and gfc.geometry_reason:
            evidence.append(f"геометрия GFC не построена: {gfc.geometry_reason}")
        if confirmed:
            evidence.append(
                "причина подтверждена: год потери GFC совпадает с годом "
                "пожара MODIS"
            )
        else:
            evidence.append("прямого подтверждения причины нет")

        features.append(
            _feature(
                area_ha=gfc.loss_area_ha,
                date_min=date(gfc_years[0], 1, 1),
                date_max=date(gfc_years[-1], 12, 31),
                delta_c_tc=delta,
                cause_status="confirmed" if confirmed else "not_established",
                evidence=evidence,
                geometry=gfc.geometry,
            )
        )

    # --- MODIS -----------------------------------------------------------
    if (
        modis.burned_pixel_centers_in_aoi > 0
        and modis.burned_area_ha > 0
        and modis.date_min is not None
        and modis.date_max is not None
    ):
        cci_year = modis.date_min.year - 1
        cci_path = _cci_raster(aoi_id, cci_year, data_path)
        mean_agb, mean_c, cci_name = _mean_agb_c(
            modis.centers, modis.centers_crs, cci_path, modis.cf_agb
        )
        delta = -(mean_c * modis.burned_area_ha) if mean_c is not None else 0.0

        evidence = [
            f"MODIS MCD64A1: {modis.burned_pixel_centers_in_aoi} из "
            f"{modis.valid_pixel_centers_in_aoi} валидных центров пикселей "
            f"в AOI с датой горения; площадь {modis.burned_area_ha:.2f} га",
            f"даты горения {modis.date_min.isoformat()}–"
            f"{modis.date_max.isoformat()}, погрешность "
            f"{modis.uncertainty_days_min}–{modis.uncertainty_days_max} дн.",
            "QA MODIS: биты 0 и 1 установлены (валидная дата)",
            "тайлы: " + ", ".join(modis.source_items),
        ]
        evidence.append(
            _delta_evidence(
                mean_agb, mean_c, cci_name, modis.burned_area_ha, modis.cf_agb
            )
        )
        if include_geometry and modis.geometry is None and modis.geometry_reason:
            evidence.append(f"геометрия MODIS не построена: {modis.geometry_reason}")

        features.append(
            _feature(
                area_ha=modis.burned_area_ha,
                date_min=modis.date_min,
                date_max=modis.date_max,
                delta_c_tc=delta,
                cause_status="confirmed",
                evidence=evidence,
                geometry=modis.geometry,
            )
        )

    # --- Sentinel-2 ------------------------------------------------------
    if (
        sentinel.status == "ok"
        and sentinel.affected_area_ha > 0
        and sentinel.before_date is not None
        and sentinel.after_date is not None
    ):
        cci_year = sentinel.before_date.year
        cci_path = _cci_raster(aoi_id, cci_year, data_path)
        mean_agb, mean_c, cci_name = _mean_agb_c(
            sentinel.centers, sentinel.centers_crs, cci_path, sentinel.cf_agb
        )
        delta = (
            -(mean_c * sentinel.affected_area_ha) if mean_c is not None else 0.0
        )

        evidence = [
            f"Sentinel-2 dNBR {sentinel.before_item} → {sentinel.after_item}: "
            f"{sentinel.affected_pixel_centers} пикселей с dNBR ≥ "
            f"{sentinel.affected_threshold:.2f} на {sentinel.affected_area_ha:.2f} га",
            f"NBR: NIR={sentinel.nir_band}, SWIR={sentinel.swir_band} "
            f"(порядок каналов из метаданных: {', '.join(sentinel.band_order)})",
            f"маска SCL: валидные классы {list(SCL_VALID_CLASSES)}, "
            f"валидных пикселей {sentinel.valid_pixel_centers_in_aoi} из "
            f"{sentinel.pixel_centers_in_aoi}",
            f"dNBR mean={sentinel.dnbr_mean:.3f}, "
            f"median={sentinel.dnbr_median:.3f}, max={sentinel.dnbr_max:.3f}",
            "причина по dNBR не устанавливается (только тяжесть изменения)",
        ]
        evidence.append(
            _delta_evidence(
                mean_agb,
                mean_c,
                cci_name,
                sentinel.affected_area_ha,
                sentinel.cf_agb,
            )
        )
        if include_geometry and sentinel.geometry is None and sentinel.geometry_reason:
            evidence.append(
                f"геометрия Sentinel-2 не построена: {sentinel.geometry_reason}"
            )

        features.append(
            _feature(
                area_ha=sentinel.affected_area_ha,
                date_min=min(sentinel.before_date, sentinel.after_date),
                date_max=max(sentinel.before_date, sentinel.after_date),
                delta_c_tc=delta,
                cause_status="not_established",
                evidence=evidence,
                geometry=sentinel.geometry,
            )
        )

    if not features:
        return features

    shares = _normalize_shares(
        [feature["properties"]["delta_c_tc"] for feature in features],
        total=total_delta_c_tc,
    )
    for feature, share in zip(features, shares):
        properties = feature["properties"]
        properties["share_of_total"] = share
        # Предупреждение о перекрытии источников — в каждой фиче.
        properties["evidence"].append(SOURCE_OVERLAP_WARNING)

    return features


def _normalize_shares(
    deltas: Sequence[float], *, total: float | None = None
) -> list[float]:
    """Нормирует вклады ``|ΔC|`` так, чтобы их сумма не превышала 1.

    При заданном ``total`` знаменатель — ``|total|``; если сумма вкладов
    из-за перекрытия источников больше 1, все shares масштабируются вниз.
    Без ``total`` знаменатель — сумма ``|ΔC|`` (сумма shares ровно 1, если
    есть ненулевые вклады), что и есть верхняя оценка полной потери.
    """
    magnitudes = [abs(float(value)) for value in deltas]
    denominator = abs(float(total)) if total is not None else sum(magnitudes)
    if denominator <= 0.0:
        return [0.0 for _ in magnitudes]

    shares = [value / denominator for value in magnitudes]
    total_share = sum(shares)
    if total_share > 1.0:
        shares = [share / total_share for share in shares]
    return [float(min(1.0, max(0.0, share))) for share in shares]


def _feature(
    *,
    area_ha: float,
    date_min: date,
    date_max: date,
    delta_c_tc: float,
    cause_status: str,
    evidence: list[str],
    geometry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Собирает GeoJSON Feature: ``geometry`` + ``properties`` контракта."""
    if date_max < date_min:
        date_min, date_max = date_max, date_min
    return {
        "type": "Feature",
        "geometry": geometry,
        "properties": {
            "area_ha": float(area_ha),
            "date_min": date_min,
            "date_max": date_max,
            "delta_c_tc": float(delta_c_tc),
            "share_of_total": 0.0,
            "cause_status": cause_status,
            "evidence": [str(item) for item in evidence],
        },
    }


def _delta_evidence(
    mean_agb: float | None,
    mean_c: float | None,
    cci_name: str | None,
    area_ha: float,
    cf_agb: float,
) -> str:
    """Строка evidence о методике оценки ΔC (с фактическим CF_AGB)."""
    if mean_agb is None or mean_c is None or cci_name is None:
        return (
            "ΔC = 0.0: нет ESA CCI Biomass за год до события, "
            "оценка по AGB недоступна"
        )
    return (
        f"ΔC = −{mean_c:.3f} т C/га × {area_ha:.2f} га; "
        f"средний AGB {mean_agb:.1f} т/га ({cci_name}) × CF_AGB={cf_agb:.2f}"
    )

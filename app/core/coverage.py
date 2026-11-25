"""Покрытие спутниковых источников для региона четырёх AOI.

Модуль полностью офлайновый: при импорте ничего не читает, сеть не
используется, ``app/data`` не требуется. Все границы зафиксированы
константами, полученными однократным чтением метаданных удалённых тайлов:

* CCI (ESA CCI Biomass v7.0) и GFC (Hansen GFC 2025 v1.13) — через
  ``rasterio.open("/vsicurl/<url>")``, поля ``ds.crs``/``ds.bounds``
  (пиксели не читались). Тайлы ``N60E030``/``N60E040`` и
  ``60N_030E``/``60N_040E`` покрывают полосу 30–50° в.д., 50–60° с.ш.;
* MODIS MCD64A1 061 — через
  ``POST https://planetarycomputer.microsoft.com/api/stac/v1/search``
  (коллекция ``modis-64A1-061``), поле ``bbox`` найденных айтемов.

Пересечение покрытий всех продуктов даёт :data:`REGION_BBOX` — рабочий
регион MVP (4 AOI). Повторный сетевой зонд для проверки констант не нужен:
диапазоны закреплены тестами :mod:`tests.test_coverage`.

MVP-правило: для каждого продукта и каждой части запрошенной геометрии
(``Polygon`` — одна часть, ``MultiPolygon`` — по части на компонент)
выбирается один тайл (см. :func:`select_tile`). Эффективная территория —
объединение эффективных частей (часть ∩ покрытие выбранного для неё тайла),
а не пересечение с объединением покрытия. За счёт выбора по каждой части
мультиполигон на стыке (Тверь в ``N60E030``, Вологда в ``N60E040``) не
теряет дальнюю часть. Предупреждение о стыке возвращается, только если
конкретная часть пересекает несколько тайлов, а выбранный MVP-тайл не
накрывает её целиком.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence

import shapely
from shapely.geometry import GeometryCollection, MultiPolygon, box
from shapely.geometry.base import BaseGeometry

from app.core.geometry import load_polygon, polygon_area_ha

# Bbox в EPSG:4326: [west, south, east, north].
BBox = tuple[float, float, float, float]

# Порог сравнения площадей: относительная и абсолютная погрешности.
_AREA_REL_TOL = 1e-9
_AREA_ABS_TOL = 1e-9

# Точность округления вычисленных границ (снимает шум плавающей точки).
_BBOX_DIGITS = 12


@dataclass(frozen=True)
class TileSpec:
    """Метаданные одного удалённого тайла продукта."""

    source_id: str
    tile_key: str
    bounds: BBox
    crs: str = "EPSG:4326"
    resolution_m: float | None = None
    roles: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProductCoverage:
    """Продукт и его тайлы; покрытие — объединение границ тайлов."""

    source_id: str
    product: str
    tiles: tuple[TileSpec, ...]

    @property
    def bounds(self) -> BBox:
        """Объединение границ тайлов продукта в EPSG:4326."""
        return _union_bounds(tile.bounds for tile in self.tiles)


@dataclass(frozen=True)
class ProductStatus:
    """Доступность продукта для запрошенной территории."""

    source_id: str
    available: bool
    bbox: BBox


@dataclass(frozen=True)
class CoverageResult:
    """Результат проверки покрытия для полигона запроса."""

    requested_bbox: BBox
    effective_bbox: BBox
    effective_geometry: BaseGeometry
    clipped: bool
    products: tuple[ProductStatus, ...]
    warnings: tuple[str, ...]


# ----------------------------- реестр покрытия -----------------------------
# Фактические границы тайлов (см. docstring модуля). Формат:
# [west, south, east, north] в EPSG:4326.

CCI_TILES: tuple[TileSpec, ...] = (
    TileSpec(
        source_id="CCI_V7",
        tile_key="N60E030",
        bounds=(30.0, 50.0, 40.0, 60.0),
        resolution_m=100.0,
        roles=("AGB", "AGB_SD"),
    ),
    TileSpec(
        source_id="CCI_V7",
        tile_key="N60E040",
        bounds=(40.0, 50.0, 50.0, 60.0),
        resolution_m=100.0,
        roles=("AGB", "AGB_SD"),
    ),
)

GFC_TILES: tuple[TileSpec, ...] = (
    TileSpec(
        source_id="GFC_2025_V113",
        tile_key="60N_030E",
        bounds=(30.0, 50.0, 40.0, 60.0),
        resolution_m=30.0,
        roles=("lossyear",),
    ),
    TileSpec(
        source_id="GFC_2025_V113",
        tile_key="60N_040E",
        bounds=(40.0, 50.0, 50.0, 60.0),
        resolution_m=30.0,
        roles=("lossyear",),
    ),
)

# MODIS-тайлы синусоидальной сетки, пересекающие регион (bbox из STAC).
MODIS_TILES: tuple[TileSpec, ...] = (
    TileSpec(
        source_id="MODIS_MCD64A1_061",
        tile_key="h19v03",
        bounds=(15.557238, 50.0, 40.0, 60.0),
        resolution_m=463.0,
        roles=("Burn_Date",),
    ),
    TileSpec(
        source_id="MODIS_MCD64A1_061",
        tile_key="h20v03",
        bounds=(31.114477, 50.0, 60.0, 60.0),
        resolution_m=463.0,
        roles=("Burn_Date",),
    ),
    TileSpec(
        source_id="MODIS_MCD64A1_061",
        tile_key="h21v03",
        bounds=(46.671715, 50.0, 80.0, 60.0),
        resolution_m=463.0,
        roles=("Burn_Date",),
    ),
)

# Порядок продуктов фиксирован: он задаёт порядок в ответе и детерминизм.
PRODUCTS: tuple[ProductCoverage, ...] = (
    ProductCoverage(
        source_id="CCI_V7",
        product="ESA CCI Biomass AGB/AGB_SD v7.0",
        tiles=CCI_TILES,
    ),
    ProductCoverage(
        source_id="GFC_2025_V113",
        product="Hansen GFC lossyear 2025 v1.13",
        tiles=GFC_TILES,
    ),
    ProductCoverage(
        source_id="MODIS_MCD64A1_061",
        product="MODIS MCD64A1 Burn Date 061",
        tiles=MODIS_TILES,
    ),
)

PRODUCTS_BY_SOURCE: Mapping[str, ProductCoverage] = {
    product.source_id: product for product in PRODUCTS
}


def _union_bounds(bounds: Sequence[BBox]) -> BBox:
    """Объединение bbox (все элементы — ``[west, south, east, north]``)."""
    items = list(bounds)
    if not items:
        raise ValueError("нельзя объединить пустой список границ")
    return (
        min(item[0] for item in items),
        min(item[1] for item in items),
        max(item[2] for item in items),
        max(item[3] for item in items),
    )


def _intersection_bounds(bounds: Sequence[BBox]) -> BBox | None:
    """Пересечение bbox; ``None``, если покрытия не пересекаются."""
    items = list(bounds)
    if not items:
        return None
    west = max(item[0] for item in items)
    south = max(item[1] for item in items)
    east = min(item[2] for item in items)
    north = min(item[3] for item in items)
    if west >= east or south >= north:
        return None
    return (west, south, east, north)


def _compute_region(products: Sequence[ProductCoverage]) -> BBox:
    """Общий регион MVP: пересечение покрытий всех продуктов.

    Пустое пересечение — ошибка конфигурации: без общего региона проверка
    покрытия бессмысленна, поэтому не подменяем его нулевым bbox.
    """
    region = _intersection_bounds([product.bounds for product in products])
    if region is None:
        raise RuntimeError(
            "конфигурация покрытия некорректна: покрытия продуктов не пересекаются"
        )
    return region


# Единственный источник истины по рабочему региону MVP (4 AOI).
REGION_BBOX: BBox = _compute_region(PRODUCTS)


def tiles_for_polygon(
    product: ProductCoverage, polygon: BaseGeometry
) -> list[TileSpec]:
    """Тайлы продукта, пересекающиеся с полигоном (в порядке реестра).

    Функция оставлена основой для выбора тайла в E2 (загрузка и вырезка).
    """
    result: list[TileSpec] = []
    for tile in product.tiles:
        intersection = shapely.intersection(polygon, box(*tile.bounds))
        if not intersection.is_empty and intersection.area > 0:
            result.append(tile)
    return result


def select_tile(
    product: ProductCoverage, polygon: BaseGeometry
) -> TileSpec | None:
    """Один тайл продукта для полигона (MVP: максимальная площадь пересечения).

    При равной площади побеждает меньший ``tile_key`` — результат
    детерминирован. ``None``, если продукт с полигоном не пересекается.
    """
    candidates: list[tuple[float, TileSpec]] = []
    for tile in product.tiles:
        intersection = shapely.intersection(polygon, box(*tile.bounds))
        if not intersection.is_empty and intersection.area > 0:
            candidates.append((float(intersection.area), tile))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (-item[0], item[1].tile_key))
    return candidates[0][1]


def _format_area(value: float) -> str:
    """Площадь для предупреждения: два знака после точки."""
    return f"{value:.2f}"


def _geometry_parts(poly: BaseGeometry) -> list[BaseGeometry]:
    """Части геометрии: по компоненте для ``MultiPolygon``, иначе одна часть.

    Для одиночного полигона возвращается сам полигон, поэтому поведение
    прежнего «одного прямоугольника» не меняется.
    """
    if isinstance(poly, MultiPolygon):
        return list(poly.geoms)
    return [poly]


def _union(geometries: Sequence[BaseGeometry]) -> BaseGeometry:
    """Объединение непустого списка геометрий (детерминированно слева направо)."""
    merged = geometries[0]
    for extra in geometries[1:]:
        merged = shapely.union(merged, extra)
    return merged


def coverage_for_polygon(
    polygon: BaseGeometry | Mapping[str, object],
) -> CoverageResult:
    """Проверяет покрытие источников для полигона в EPSG:4326.

    Параметры:
    * ``polygon`` — shapely-геометрия или GeoJSON (Polygon/MultiPolygon).

    Возвращает :class:`CoverageResult`:
    * ``requested_bbox`` — bbox запроса;
    * ``effective_geometry``/``effective_bbox`` — объединение эффективных
      частей (часть ∩ покрытие выбранного для неё тайла), пересечённое по всем
      продуктам и в пределах :data:`REGION_BBOX`;
    * ``clipped`` — запрошенная площадь больше использованной;
    * ``products`` — доступность каждого продукта (есть тайл для каждой части)
      и его bbox;
    * ``warnings`` — предупреждения по-русски (обрезка, стык тайлов и
      недоступные источники), порядок детерминирован.

    Полностью вне покрытия даёт пустую геометрию и ``effective_bbox``
    ``[0, 0, 0, 0]``; ``clipped=True``.
    """
    poly = load_polygon(polygon) if not isinstance(polygon, BaseGeometry) else polygon
    if poly.is_empty:
        raise ValueError("полигон не может быть пустым")

    requested_area = polygon_area_ha(poly)
    if requested_area <= 0.0:
        raise ValueError("полигон должен иметь положительную площадь")

    parts = _geometry_parts(poly)
    product_statuses: list[ProductStatus] = []
    # Эффективная геометрия каждого продукта: объединение эффективных частей.
    product_effectives: list[BaseGeometry] = []
    # Пары (source_id, tile_key) для стыковых предупреждений; порядок — продукт,
    # затем часть; повторы убираются с сохранением первого вхождения.
    seam_hits: list[tuple[str, str]] = []

    for product in PRODUCTS:
        part_effectives: list[BaseGeometry] = []
        covered_parts = 0
        for part in parts:
            selected = select_tile(product, part)
            if selected is None:
                # Для этой части покрытия продукта нет.
                continue
            tile_box = box(*selected.bounds)
            covered = shapely.intersection(part, tile_box)
            if covered.is_empty or covered.area <= 0:
                continue
            part_effectives.append(covered)
            covered_parts += 1

            # Стык: конкретная часть задевает несколько тайлов, а выбранный
            # MVP-тайл не накрывает её целиком.
            if len(tiles_for_polygon(product, part)) > 1 and not tile_box.covers(
                part
            ):
                seam_hits.append((product.source_id, selected.tile_key))

        available = covered_parts == len(parts)
        product_statuses.append(
            ProductStatus(
                source_id=product.source_id,
                available=available,
                bbox=product.bounds,
            )
        )
        product_effectives.append(
            _union(part_effectives) if part_effectives else GeometryCollection()
        )

    # Общая эффективная территория — пересечение покрытий всех продуктов
    # (в пределах общего региона MVP).
    effective_geometry = product_effectives[0]
    for extra in product_effectives[1:]:
        effective_geometry = shapely.intersection(effective_geometry, extra)
    effective_geometry = shapely.intersection(
        effective_geometry, box(*REGION_BBOX)
    )

    if effective_geometry.is_empty or effective_geometry.area <= 0:
        effective_geometry = GeometryCollection()
        effective_bbox: BBox = (0.0, 0.0, 0.0, 0.0)
    else:
        effective_bbox = tuple(
            round(float(value), _BBOX_DIGITS)
            for value in effective_geometry.bounds
        )

    effective_area = (
        0.0 if effective_geometry.is_empty else polygon_area_ha(effective_geometry)
    )
    tolerance = max(_AREA_ABS_TOL, requested_area * _AREA_REL_TOL)
    clipped = (requested_area - effective_area) > tolerance

    warnings: list[str] = []
    if clipped:
        warnings.append(
            "территория обрезана до покрытия источников: "
            f"запрошено {_format_area(requested_area)} га, "
            f"использовано {_format_area(effective_area)} га"
        )
    # Стыковые предупреждения: дедупликация по (source_id, tile_key) с
    # сохранением порядка первого вхождения (продукты, затем части).
    seen_seam: set[tuple[str, str]] = set()
    for source_id, tile_key in seam_hits:
        if (source_id, tile_key) in seen_seam:
            continue
        seen_seam.add((source_id, tile_key))
        warnings.append(
            f"источник {source_id}: часть запрошенной территории пересекает "
            f"несколько тайлов, MVP использует один тайл {tile_key}; часть "
            "территории за стыком тайлов не загружается"
        )
    for status in product_statuses:
        if not status.available:
            warnings.append(
                f"источник {status.source_id} недоступен для запрошенной территории"
            )

    requested_bbox: BBox = tuple(float(value) for value in poly.bounds)
    return CoverageResult(
        requested_bbox=requested_bbox,
        effective_bbox=effective_bbox,
        effective_geometry=effective_geometry,
        clipped=clipped,
        products=tuple(product_statuses),
        warnings=tuple(warnings),
    )


__all__ = [
    "BBox",
    "CCI_TILES",
    "CoverageResult",
    "GFC_TILES",
    "MODIS_TILES",
    "PRODUCTS",
    "PRODUCTS_BY_SOURCE",
    "ProductCoverage",
    "ProductStatus",
    "REGION_BBOX",
    "TileSpec",
    "coverage_for_polygon",
    "select_tile",
    "tiles_for_polygon",
]

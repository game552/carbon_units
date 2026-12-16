"""Покрытие спутниковых источников для произвольного полигона.

Модуль полностью офлайновый: при импорте ничего не читает, сеть не
используется, ``app/data`` не требуется. Реестр тайлов строится в
:mod:`app.core.tiles` из сеток:

* CCI (ESA CCI Biomass v7.0) — 10°×10°, ключи ``N60E030``/``N60W010``;
* GFC (Hansen GFC 2025 v1.13) — 10°×10°, ключи ``60N_030E``/``60N_010W``;
* MODIS MCD64A1 061 — синусоидальная сетка ``hHHvVV``.

В отличие от прежнего MVP «один тайл на часть» эффективная территория —
это полигон ∩ **фактическое покрытие CCI** (CCI обязателен), а для каждой
части берутся все пересекающиеся тайлы. Покрытие продукта задаётся
:data:`app.core.tiles.PRODUCT_FOOTPRINTS`: CCI — ``[-80, 80]`` по широте,
GFC — ``[-60, 80]``, MODIS — весь мир. Полюса/океан вне footprint продукта
дают ``available=False`` без обращения к сети.

GFC/MODIS вспомогательные: их пробелы не обрезают CCI-результат, а только
отражаются в ``products[].available`` и предупреждении. Полигон,
пересекающий антимеридиан, предварительно режется на части
(:func:`app.core.tiles.split_antimeridian`), чтобы не терять территорию.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Mapping, Sequence

import shapely
from shapely.geometry import GeometryCollection, box
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union

from app.core import tiles
from app.core.geometry import load_polygon, polygon_area_ha
from app.core.tiles import BBox, TileSpec, split_antimeridian

# Порог сравнения площадей: относительная и абсолютная погрешности.
_AREA_REL_TOL = 1e-9
_AREA_ABS_TOL = 1e-9

# Точность округления вычисленных границ (снимает шум плавающей точки).
_BBOX_DIGITS = 12


@dataclass(frozen=True)
class ProductCoverage:
    """Продукт и его тайлы; покрытие — объединение границ тайлов."""

    source_id: str
    product: str
    tiles: tuple[TileSpec, ...]
    footprint: BBox | None = None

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


# CCI: глобальная сетка ∩ footprint (полная долгота, широта -80..80).
CCI_TILES: tuple[TileSpec, ...] = tiles.cci_tiles(-180.0, -90.0, 180.0, 90.0)

# GFC: глобальная сетка ∩ footprint (полная долгота, широта -60..80).
GFC_TILES: tuple[TileSpec, ...] = tiles.gfc_tiles(-180.0, -90.0, 180.0, 90.0)

# MODIS: глобальная синусоидальная сетка (весь мир).
MODIS_TILES: tuple[TileSpec, ...] = tiles.modis_tiles(-180.0, -90.0, 180.0, 90.0)

# Порядок продуктов фиксирован: он задаёт порядок в ответе и детерминизм.
PRODUCTS: tuple[ProductCoverage, ...] = (
    ProductCoverage(
        source_id=tiles.CCI_SOURCE_ID,
        product="ESA CCI Biomass AGB/AGB_SD v7.0",
        tiles=CCI_TILES,
        footprint=tiles.PRODUCT_FOOTPRINTS[tiles.CCI_SOURCE_ID],
    ),
    ProductCoverage(
        source_id=tiles.GFC_SOURCE_ID,
        product="Hansen GFC lossyear 2025 v1.13",
        tiles=GFC_TILES,
        footprint=tiles.PRODUCT_FOOTPRINTS[tiles.GFC_SOURCE_ID],
    ),
    ProductCoverage(
        source_id=tiles.MODIS_SOURCE_ID,
        product="MODIS MCD64A1 Burn Date 061",
        tiles=MODIS_TILES,
        footprint=tiles.PRODUCT_FOOTPRINTS[tiles.MODIS_SOURCE_ID],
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
    """Общий регион: пересечение покрытий всех продуктов.

    Пустое пересечение — ошибка конфигурации: без общего региона проверка
    покрытия бессмысленна, поэтому не подменяем его нулевым bbox.
    """
    region = _intersection_bounds([product.bounds for product in products])
    if region is None:
        raise RuntimeError(
            "конфигурация покрытия некорректна: покрытия продуктов не пересекаются"
        )
    return region


# Оставлен для совместимости публичного API (исторический «рабочий регион»).
REGION_BBOX: BBox = _compute_region(PRODUCTS)


# Кэш пространственных индексов тайлов по ``source_id``: сетка продуктов
# неизменна в процессе, а ``ProductCoverage`` не хэшируется целиком.
_TILE_INDEX_CACHE: dict[str, tuple[shapely.STRtree, tuple[TileSpec, ...]]] = {}


def _tile_index(product: ProductCoverage) -> tuple[shapely.STRtree, tuple[TileSpec, ...]]:
    """Пространственный индекс bbox тайлов продукта (строится один раз)."""
    cached = _TILE_INDEX_CACHE.get(product.source_id)
    if cached is None:
        boxes = [box(*tile.bounds) for tile in product.tiles]
        cached = (shapely.STRtree(boxes), product.tiles)
        _TILE_INDEX_CACHE[product.source_id] = cached
    return cached


def _tiles_for_parts(
    product: ProductCoverage, parts: Sequence[BaseGeometry]
) -> list[TileSpec]:
    """Тайлы продукта, пересекающие хотя бы одну часть (порядок реестра)."""
    tree, all_tiles = _tile_index(product)
    found: set[int] = set()
    for part in parts:
        for raw_index in tree.query(part):
            found.add(int(raw_index))
    result: list[TileSpec] = []
    for index in sorted(found):
        tile = all_tiles[index]
        tile_box = box(*tile.bounds)
        for part in parts:
            if not tiles._bbox_intersects(tile.bounds, part.bounds):
                continue
            intersection = shapely.intersection(part, tile_box)
            if not intersection.is_empty and intersection.area > 0:
                result.append(tile)
                break
    return result


def _tile_hits(
    product: ProductCoverage, polygon: BaseGeometry
) -> list[tuple[float, TileSpec]]:
    """Пары (площадь пересечения, тайл) по частям, в порядке убывания площади.

    Кандидаты отбираются через кэшированный STRtree (``_tiles_for_parts``),
    а не линейным перебором всех тайлов продукта.
    """
    parts = split_antimeridian(polygon)
    candidates: list[tuple[float, TileSpec]] = []
    for tile in _tiles_for_parts(product, parts):
        tile_box = box(*tile.bounds)
        area = 0.0
        for part in parts:
            if not tiles._bbox_intersects(tile.bounds, part.bounds):
                continue
            intersection = shapely.intersection(part, tile_box)
            if not intersection.is_empty and intersection.area > 0:
                area += float(intersection.area)
        if area > 0.0:
            candidates.append((area, tile))
    candidates.sort(key=lambda item: (-item[0], item[1].tile_key))
    return candidates


def tiles_for_polygon(
    product: ProductCoverage, polygon: BaseGeometry
) -> list[TileSpec]:
    """Все тайлы продукта, пересекающие полигон/мультиполигон."""
    return _tiles_for_parts(product, split_antimeridian(polygon))


def select_tile(
    product: ProductCoverage, polygon: BaseGeometry
) -> TileSpec | None:
    """Один тайл продукта с максимальной площадью пересечения.

    Оставлен для совместимости сетевого конвейера (E2 загрузит все тайлы);
    при равной площади побеждает меньший ``tile_key``. ``None``, если
    продукт с полигоном не пересекается.
    """
    hits = _tile_hits(product, polygon)
    return hits[0][1] if hits else None


def _format_area(value: float) -> str:
    """Площадь для предупреждения: два знака после точки."""
    return f"{value:.2f}"


def _product_union(tile_list: Sequence[TileSpec]) -> BaseGeometry:
    """Объединение bbox тайлов продукта (пусто — пустая коллекция)."""
    if not tile_list:
        return GeometryCollection()
    return unary_union([box(*tile.bounds) for tile in tile_list])


@lru_cache(maxsize=1)
def _cci_coverage() -> BaseGeometry:
    """Кэш объединения bbox всех тайлов CCI (не меняется в процессе)."""
    return _product_union(PRODUCTS_BY_SOURCE[tiles.CCI_SOURCE_ID].tiles)


def _has_tile_for_each_part(
    product: ProductCoverage, parts: Sequence[BaseGeometry]
) -> bool:
    """Покрыт ли продуктом каждый участок запроса (а не просто задет)."""
    for part in parts:
        tiles = _tiles_for_parts(product, [part])
        if not tiles:
            return False
        covered = unary_union([box(*tile.bounds) for tile in tiles])
        remaining = shapely.difference(part, covered)
        tolerance = max(_AREA_ABS_TOL, float(part.area) * _AREA_REL_TOL)
        if not remaining.is_empty and float(remaining.area) > tolerance:
            return False
    return True


def coverage_for_polygon(
    polygon: BaseGeometry | Mapping[str, object],
) -> CoverageResult:
    """Проверяет покрытие источников для полигона в EPSG:4326.

    Параметры:
    * ``polygon`` — shapely-геометрия или GeoJSON (Polygon/MultiPolygon).

    Возвращает :class:`CoverageResult`:
    * ``requested_bbox`` — bbox запроса;
    * ``effective_geometry``/``effective_bbox`` — полигон ∩ покрытие CCI
      (все пересекающиеся тайлы CCI), части антимеридиана объединены;
    * ``clipped`` — запрошенная площадь больше использованной;
    * ``products`` — доступность каждого продукта (есть тайл под каждой
      частью запроса) и его bbox;
    * ``warnings`` — предупреждения по-русски (обрезка и недоступные
      источники), порядок детерминирован.

    Полностью вне покрытия CCI даёт пустую геометрию и ``effective_bbox``
    ``[0, 0, 0, 0]``; ``clipped=True``.
    """
    poly = load_polygon(polygon) if not isinstance(polygon, BaseGeometry) else polygon
    if poly.is_empty:
        raise ValueError("полигон не может быть пустым")

    parts = split_antimeridian(poly)
    if not parts:
        raise ValueError("полигон должен иметь положительную площадь")
    requested_area = sum(polygon_area_ha(part) for part in parts)
    if requested_area <= 0.0:
        raise ValueError("полигон должен иметь положительную площадь")

    # CCI обязателен: эффективная территория обрезается только его покрытием.
    cci_coverage = _cci_coverage()

    effective_parts: list[BaseGeometry] = []
    if not cci_coverage.is_empty:
        for part in parts:
            covered = shapely.intersection(part, cci_coverage)
            if not covered.is_empty and covered.area > 0:
                effective_parts.append(covered)
    effective_geometry = (
        unary_union(effective_parts) if effective_parts else GeometryCollection()
    )

    if effective_geometry.is_empty or effective_geometry.area <= 0:
        effective_geometry = GeometryCollection()
        effective_bbox: BBox = (0.0, 0.0, 0.0, 0.0)
        effective_area = 0.0
    else:
        effective_bbox = tuple(
            round(float(value), _BBOX_DIGITS)
            for value in effective_geometry.bounds
        )
        effective_area = polygon_area_ha(effective_geometry)

    # Обрезка определяется геометрически, а не разностью площадей: у
    # равновеликой проекции площадь зависит от числа вершин на границе,
    # поэтому топологически совпадающие геометрии могли дать ложный клип.
    requested_union = unary_union(parts)
    remaining = shapely.difference(requested_union, cci_coverage)
    remaining_area_deg2 = 0.0 if remaining.is_empty else float(remaining.area)
    tolerance = max(_AREA_ABS_TOL, float(requested_union.area) * _AREA_REL_TOL)
    clipped = remaining_area_deg2 > tolerance

    product_statuses: list[ProductStatus] = []
    for product in PRODUCTS:
        if product.source_id == tiles.CCI_SOURCE_ID:
            # CCI обязателен: эффективная территория уже обрезана его
            # покрытием, поэтому доступность считается по ней, а не по
            # исходному запросу (иначе частичный клип ложно давал «нет CCI»).
            available = not effective_geometry.is_empty
        else:
            # Вспомогательные продукты: пробел на любой части запроса даёт
            # warning, но не обрезает CCI-результат.
            available = _has_tile_for_each_part(product, parts)
        product_statuses.append(
            ProductStatus(
                source_id=product.source_id,
                available=available,
                bbox=product.bounds,
            )
        )

    warnings: list[str] = []
    if clipped:
        warnings.append(
            "территория обрезана до покрытия источников: "
            f"запрошено {_format_area(requested_area)} га, "
            f"использовано {_format_area(effective_area)} га"
        )
    for status in product_statuses:
        if status.available:
            continue
        # Не дублируем «CCI недоступен» вместе с предупреждением об обрезке:
        # обрезка уже сообщает, что часть территории вне покрытия CCI.
        if status.source_id == tiles.CCI_SOURCE_ID and clipped:
            continue
        warnings.append(
            f"источник {status.source_id} недоступен для запрошенной территории"
        )

    # Для дата-линии bbox — объединение частей (иначе получается полоса 340°).
    requested_bbox: BBox = (
        min(float(part.bounds[0]) for part in parts),
        min(float(part.bounds[1]) for part in parts),
        max(float(part.bounds[2]) for part in parts),
        max(float(part.bounds[3]) for part in parts),
    )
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

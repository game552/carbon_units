"""Офлайновый реестр тайлов источников и разбиение по антимеридиану.

Модуль не читает сеть и ``app/data``: сетки тайлов строятся из bbox
арифметикой. Это заменяет прежний хардкод двух тайлов CCI/GFC и трёх
тайлов MODIS: для произвольного полигона в России и Европе возвращаются
все пересекающиеся тайлы.

Схемы имён (предполагаемая сетка; проверить при доступе к источникам):

* CCI — 10°×10°, младший разряд широты — северная кромка тайла,
  младший разряд долготы — западная кромка: ``N60E030`` покрывает
  50–60° с.ш., 30–40° в.д.; ``W``/``S`` — западное/южное полушария
  (``N60W010``, ``S10E020``).
* GFC (Hansen) — та же сетка 10°×10°, но порядок обратный:
  ``60N_030E`` = северная кромка 60°, западная 30°.

Ожидаемое покрытие (в этой среде сеть недоступна, требуется проверка):

* CCI в рабочем регионе присутствует примерно до 80° с.ш. (тайл ``N80``)
  и до 30° ю.ш. включительно; ``N90`` не публикуется.
* GFC: от ``50S`` (южная кромка −60°) до ``80N``; ``90N``/``60S`` нет.

MODIS MCD64A1 живёт на синусоидальной сетке ``hHHvVV``; границы тайла в
EPSG:4326 считаются по формуле синусоидальной проекции (x = R·lon·cos φ),
поэтому остаются офлайновыми и детерминированными.

``shortcut:`` покрытие CCI/GFC моделируется прямоугольной сеткой, а не
пословным наличием файлов на сервере (океанские тайлы местами 404). Для
России+Европы все нужные тайлы есть; уточнять при выходе за регион.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from dataclasses import dataclass

import numpy as np
import shapely
from shapely.geometry import GeometryCollection, LineString, MultiPolygon
from shapely.geometry.base import BaseGeometry
from shapely.ops import split, unary_union

# Bbox в EPSG:4326: [west, south, east, north].
BBox = tuple[float, float, float, float]

# Размер ячейки сетки CCI/GFC.
GRID_DEG = 10.0

# Рабочий предел сетки CCI (тайл ``N80``) — см. docstring.
CCI_SOURCE_ID = "CCI_V7"
CCI_LAT_MIN = 30.0
CCI_LAT_MAX = 80.0

# GFC покрывает от ``50S`` (южная кромка −60°) до ``80N``.
GFC_SOURCE_ID = "GFC_2025_V113"
GFC_LAT_MIN = -60.0
GFC_LAT_MAX = 80.0

# MODIS: 36 колонок h и 18 строк v по 10°.
MODIS_SOURCE_ID = "MODIS_MCD64A1_061"
_MODIS_H_COUNT = 36
_MODIS_V_COUNT = 18

# Защита от деления на cos(φ) полюса при расчёте bbox MODIS.
_COS_EPS = 1e-9

# Точность сравнения границ (снимает шум плавающей точки).
_ROUND_DIGITS = 9


@dataclass(frozen=True)
class TileSpec:
    """Метаданные одного удалённого тайла продукта."""

    source_id: str
    tile_key: str
    bounds: BBox
    crs: str = "EPSG:4326"
    resolution_m: float | None = None
    roles: tuple[str, ...] = ()


def _int_edge(value: float) -> int:
    """Целая кромка сетки, устойчивая к шуму плавающей точки."""
    return int(round(float(value)))


def _lat_label_cci(north_edge: int) -> str:
    """Северная кромка CCI: ``N60`` / ``S10`` (0 — ``N00``)."""
    if north_edge < 0:
        return f"S{abs(north_edge):02d}"
    return f"N{north_edge:02d}"


def _lon_label_cci(west_edge: int) -> str:
    """Западная кромка CCI: ``E030`` / ``W010``."""
    if west_edge < 0:
        return f"W{abs(west_edge):03d}"
    return f"E{west_edge:03d}"


def _lat_label_gfc(north_edge: int) -> str:
    """Северная кромка GFC: ``60N`` / ``10S`` (0 — ``00N``)."""
    if north_edge < 0:
        return f"{abs(north_edge):02d}S"
    return f"{north_edge:02d}N"


def _lon_label_gfc(west_edge: int) -> str:
    """Западная кромка GFC: ``030E`` / ``010W``."""
    if west_edge < 0:
        return f"{abs(west_edge):03d}W"
    return f"{west_edge:03d}E"


def cci_tile_key(west: float, north: float) -> str:
    """Ключ тайла CCI по западной и северной кромкам ячейки."""
    return f"{_lat_label_cci(_int_edge(north))}{_lon_label_cci(_int_edge(west))}"


def gfc_tile_key(west: float, north: float) -> str:
    """Ключ тайла GFC по западной и северной кромкам ячейки."""
    return f"{_lat_label_gfc(_int_edge(north))}_{_lon_label_gfc(_int_edge(west))}"


def _cell_indices(
    west: float, south: float, east: float, north: float
) -> Iterator[tuple[int, int]]:
    """Индексы ячеек 10°, покрывающих bbox (j — долгота, k — широта).

    Ячейка ``(j, k)`` занимает ``[j·10, (j+1)·10] × [k·10, (k+1)·10]``.
    Границы выравниваются наружу, чтобы bbox не терял края.
    """
    j_start = math.floor(west / GRID_DEG)
    j_end = math.ceil(east / GRID_DEG) - 1
    k_start = math.floor(south / GRID_DEG)
    k_end = math.ceil(north / GRID_DEG) - 1
    for k in range(k_start, k_end + 1):
        for j in range(j_start, j_end + 1):
            yield j, k


def cci_tiles(
    west: float,
    south: float,
    east: float,
    north: float,
    *,
    source_id: str = CCI_SOURCE_ID,
) -> tuple[TileSpec, ...]:
    """Все тайлы CCI, пересекающие bbox, в детерминированном порядке."""
    south = max(south, CCI_LAT_MIN)
    north = min(north, CCI_LAT_MAX)
    if south >= north:
        return ()
    tiles: list[TileSpec] = []
    for j, k in _cell_indices(west, south, east, north):
        bounds = (
            float(j * GRID_DEG),
            float(k * GRID_DEG),
            float((j + 1) * GRID_DEG),
            float((k + 1) * GRID_DEG),
        )
        tiles.append(
            TileSpec(
                source_id=source_id,
                tile_key=cci_tile_key(bounds[0], bounds[3]),
                bounds=bounds,
                resolution_m=100.0,
                roles=("AGB", "AGB_SD"),
            )
        )
    tiles.sort(key=_tile_order)
    return tuple(tiles)


def gfc_tiles(
    west: float,
    south: float,
    east: float,
    north: float,
    *,
    source_id: str = GFC_SOURCE_ID,
) -> tuple[TileSpec, ...]:
    """Все тайлы GFC, пересекающие bbox, в детерминированном порядке."""
    south = max(south, GFC_LAT_MIN)
    north = min(north, GFC_LAT_MAX)
    if south >= north:
        return ()
    tiles: list[TileSpec] = []
    for j, k in _cell_indices(west, south, east, north):
        bounds = (
            float(j * GRID_DEG),
            float(k * GRID_DEG),
            float((j + 1) * GRID_DEG),
            float((k + 1) * GRID_DEG),
        )
        tiles.append(
            TileSpec(
                source_id=source_id,
                tile_key=gfc_tile_key(bounds[0], bounds[3]),
                bounds=bounds,
                resolution_m=30.0,
                roles=("lossyear",),
            )
        )
    tiles.sort(key=_tile_order)
    return tuple(tiles)


def _modis_bounds(h: int, v: int) -> BBox:
    """bbox тайла ``hHHvVV`` синусоидальной сетки в EPSG:4326.

    ``x = R·lon·cos φ``; кромки тайла в метрах постоянны, поэтому долгота
    кромки на широте φ равна ``x / (R·cos φ)``. Берём огибающую по южной и
    северной кромкам полосы ``v``.
    """
    delta = math.radians(GRID_DEG)
    x0 = -math.pi + h * delta
    x1 = x0 + delta
    south = 90.0 - (v + 1) * GRID_DEG
    north = 90.0 - v * GRID_DEG
    cos_s = max(math.cos(math.radians(south)), _COS_EPS)
    cos_n = max(math.cos(math.radians(north)), _COS_EPS)
    west = math.degrees(min(x0 / cos_s, x0 / cos_n))
    east = math.degrees(max(x1 / cos_s, x1 / cos_n))
    west = max(-180.0, min(180.0, west))
    east = max(-180.0, min(180.0, east))
    return (west, south, east, north)


def modis_tiles(
    west: float,
    south: float,
    east: float,
    north: float,
    *,
    source_id: str = MODIS_SOURCE_ID,
) -> tuple[TileSpec, ...]:
    """Все тайлы MODIS, чей bbox пересекает bbox запроса.

    Сетка синусоидальная, поэтому bbox — приближение (как и раньше);
    перебираем 36×18 ячеек и оставляем пересекающиеся. Жёсткого списка
    из трёх тайлов больше нет.
    """
    tiles: list[TileSpec] = []
    for v in range(_MODIS_V_COUNT):
        for h in range(_MODIS_H_COUNT):
            bounds = _modis_bounds(h, v)
            if _bbox_intersects(bounds, (west, south, east, north)):
                tiles.append(
                    TileSpec(
                        source_id=source_id,
                        tile_key=f"h{h:02d}v{v:02d}",
                        bounds=bounds,
                        resolution_m=463.0,
                        roles=("Burn_Date",),
                    )
                )
    tiles.sort(key=_tile_order)
    return tuple(tiles)


def _tile_order(tile: TileSpec) -> tuple[float, float, str]:
    """Детерминированный порядок: снизу вверх, затем с запада на восток."""
    west, south, _east, _north = tile.bounds
    return (round(south, _ROUND_DIGITS), round(west, _ROUND_DIGITS), tile.tile_key)


def _bbox_intersects(a: BBox, b: BBox) -> bool:
    """Пересекаются ли два bbox (граница касания не считается)."""
    return not (a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1])


def _crosses_antimeridian(geometry: BaseGeometry) -> bool:
    """Пересекает ли геометрия ±180 (узкий скачок долготы в кольце).

    Широкий обычный полигон (например, -30..180) не считается
    пересекающим дату-линию: у него нет ребра с почти полным оборотом.
    Полный мир (-180..180) тоже не режем.
    """
    minx, _miny, maxx, _maxy = geometry.bounds
    if minx <= -180.0 + 1e-9 and maxx >= 180.0 - 1e-9:
        return False
    for poly in _iter_polygons(geometry):
        rings = [poly.exterior, *poly.interiors]
        for ring in rings:
            xs = np.asarray(ring.coords, dtype=float)[:, 0]
            if xs.size < 2:
                continue
            if bool((np.abs(np.diff(xs)) > 270.0).any()):
                return True
    return False


def _shift_negative_east(coords: np.ndarray) -> np.ndarray:
    """Сдвигает отрицательные долготы на +360°, делая полигон непрерывным."""
    result = np.array(coords, dtype=float, copy=True)
    result[:, 0] = np.where(result[:, 0] < 0.0, result[:, 0] + 360.0, result[:, 0])
    return result


def _shift_from_dateline(coords: np.ndarray) -> np.ndarray:
    """Возвращает долготы ≥ 180° обратно в диапазон [−180, 180]."""
    result = np.array(coords, dtype=float, copy=True)
    result[:, 0] = np.where(result[:, 0] >= 180.0, result[:, 0] - 360.0, result[:, 0])
    return result


def _iter_polygons(geometry: BaseGeometry) -> Iterator[BaseGeometry]:
    """Полигональные компоненты геометрии без пустых (рекурсивно)."""
    if geometry.is_empty:
        return
    if isinstance(geometry, (MultiPolygon, GeometryCollection)):
        for geom in geometry.geoms:
            yield from _iter_polygons(geom)
        return
    yield geometry


def split_antimeridian(geometry: BaseGeometry) -> list[BaseGeometry]:
    """Разбивает полигон(ы), пересекающие ±180, на части по обе стороны.

    Для обычной геометрии возвращает её компоненты как есть. Полигон,
    заданный координатами через дату-линию (например, 170°…−170°),
    сдвигается на +360°, режется по 180° и сдвигается обратно, поэтому
    площадь и покрытие не теряются. Порядок частей детерминирован.
    """
    parts: list[BaseGeometry] = []
    for piece in _iter_polygons(geometry):
        if not _crosses_antimeridian(piece):
            parts.append(piece)
            continue
        shifted = shapely.transform(piece, _shift_negative_east)
        cutter = LineString([(180.0, -90.0), (180.0, 90.0)])
        for chunk in _iter_polygons(split(shifted, cutter)):
            # Восточный осколок (за 180°) возвращаем в западное полушарие.
            if chunk.bounds[0] >= 180.0 - 1e-9:
                chunk = shapely.transform(chunk, _shift_from_dateline)
            if not chunk.is_empty and chunk.area > 0.0:
                parts.append(chunk)
    parts.sort(
        key=lambda geom: (
            round(geom.bounds[0], _ROUND_DIGITS),
            round(geom.bounds[1], _ROUND_DIGITS),
            round(geom.bounds[2], _ROUND_DIGITS),
            round(geom.bounds[3], _ROUND_DIGITS),
        )
    )
    return parts


def merge_parts(parts: list[BaseGeometry]) -> BaseGeometry:
    """Объединяет части в одну геометрию (пустой список — пустая коллекция)."""
    if not parts:
        return shapely.GeometryCollection()
    return unary_union(parts)


__all__ = [
    "BBox",
    "CCI_LAT_MAX",
    "CCI_LAT_MIN",
    "CCI_SOURCE_ID",
    "GFC_LAT_MAX",
    "GFC_LAT_MIN",
    "GFC_SOURCE_ID",
    "GRID_DEG",
    "MODIS_SOURCE_ID",
    "TileSpec",
    "cci_tile_key",
    "cci_tiles",
    "gfc_tile_key",
    "gfc_tiles",
    "merge_parts",
    "modis_tiles",
    "split_antimeridian",
]

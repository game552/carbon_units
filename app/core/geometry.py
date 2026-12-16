"""Геометрия полигонов и AOI: площади в равновеликой проекции.

Модуль чистый: при импорте ничего не читает и не открывает файлов, все
операции выполняются по переданным объектам.

Выбор равновеликой проекции
--------------------------
Для честного сравнения площадей географические координаты (EPSG:4326)
нужно перепроецировать в равновеликую проекцию — иначе один и тот же
квадрат в градусах даёт разную площадь в метрах на разных широтах.

По умолчанию берём коническую равновеликую LAEA (Lambert Azimuthal Equal
Area) с начальным меридианом и широтой начала в центроиде полигона. Это
локальная равновеликая проекция: искажения формы минимальны рядом с
участком, а площадь сохраняется точно. На масштабе лесного участка
(единицы–сотни км) этого достаточно.

Для крупных/глобальных полигонов (размах > 90° по долготе или > 60° по
широте) локальная LAEA некорректна, поэтому используется глобальная
равновеликая EPSG:6933 (WGS 84 / NSIDC EASE-Grid 2.0 Global).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any, Mapping

import numpy as np
import shapely
from pyproj import CRS, Transformer
from rasterio.transform import Affine
from rasterio.windows import from_bounds
from shapely.geometry import shape as geojson_shape
from shapely.geometry.base import BaseGeometry

# Площадь одного гектара в квадратных метрах.
_M2_PER_HA = 1e4

# Глобальная равновеликая проекция — запасной вариант для крупных полигонов.
_GLOBAL_EQUAL_AREA = CRS.from_epsg(6933)

# Порог, после которого локальная LAEA не подходит.
_MAX_LOCAL_LON_SPAN = 90.0
_MAX_LOCAL_LAT_SPAN = 60.0

# Поддерживаемые типы GeoJSON-геометрий.
_GEOJSON_GEOMETRY_TYPES = {
    "Polygon",
    "MultiPolygon",
    "LineString",
    "MultiLineString",
    "Point",
    "MultiPoint",
    "GeometryCollection",
}

# Допустимые идентификаторы AOI: используются как имя каталога в путях.
_AOI_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")

# Размер чанка при расчёте площадей пикселей: ограничивает пик памяти shapely.
_PIXEL_AREA_CHUNK_PIXELS = 200_000
# Бюджет кэша массивов площадей: число записей и суммарные байты.
_PIXEL_AREA_CACHE_MAX_ENTRIES = 32
_PIXEL_AREA_CACHE_MAX_BYTES = 64 * 1024 * 1024
_PIXEL_AREA_CACHE: OrderedDict[tuple, np.ndarray] = OrderedDict()
_PIXEL_AREA_CACHE_BYTES = 0
_PIXEL_AREA_CACHE_LOCK = threading.Lock()


def validate_aoi_id(aoi_id: str) -> str:
    """Проверяет ``aoi_id`` перед подстановкой в путь (защита от обхода каталога).

    Разрешены только буквы латиницы, цифры, ``_`` и ``-``; иначе ``ValueError``.
    """
    if not isinstance(aoi_id, str) or not _AOI_ID_RE.fullmatch(aoi_id):
        raise ValueError(
            f"недопустимый aoi_id {aoi_id!r}: разрешены A-Z, a-z, 0-9, '_' и '-'"
        )
    return aoi_id


def load_polygon(
    source: Mapping[str, Any] | str | os.PathLike[str] | BaseGeometry,
    *,
    feature_id: str | None = None,
) -> BaseGeometry:
    """Загружает полигон из GeoJSON (dict, Feature, Polygon/MultiPolygon) или файла.

    Поддерживаются:
    * готовая ``shapely``-геометрия (возвращается как есть);
    * GeoJSON-геометрия (``Polygon``/``MultiPolygon``);
    * ``Feature`` (берётся поле ``geometry``);
    * ``FeatureCollection`` — выбор по ``feature_id`` (сверяется с ``id``
      и свойствами ``request_id``/``aoi_id``) либо единственная фича;
    * путь к ``.geojson``-файлу (читается в UTF-8).

    Координаты предполагаются в EPSG:4326 (широта/долгота).
    """
    if isinstance(source, BaseGeometry):
        return source

    if isinstance(source, (str, os.PathLike)):
        data = json.loads(Path(source).read_text(encoding="utf-8"))
        return load_polygon(data, feature_id=feature_id)

    if not isinstance(source, Mapping):
        raise TypeError(f"ожидался GeoJSON dict, путь или shapely-геометрия, получено {type(source)!r}")

    geometry_type = source.get("type")
    if geometry_type == "FeatureCollection":
        features = list(source.get("features", []))
        if not features:
            raise ValueError("FeatureCollection не содержит фич")
        feature = _select_feature(features, feature_id)
        return load_polygon(feature)
    if geometry_type == "Feature":
        geometry = source.get("geometry")
        if geometry is None:
            raise ValueError("у Feature отсутствует geometry")
        return load_polygon(geometry)
    if geometry_type in _GEOJSON_GEOMETRY_TYPES:
        return geojson_shape(source)

    raise ValueError(f"неподдерживаемый тип GeoJSON: {geometry_type!r}")


def _select_feature(
    features: list[Mapping[str, Any]], feature_id: str | None
) -> Mapping[str, Any]:
    """Выбирает фичу из FeatureCollection по id или как единственную."""
    if feature_id is None:
        if len(features) != 1:
            raise ValueError(
                "в FeatureCollection несколько фич — укажите feature_id"
            )
        return features[0]

    for feature in features:
        properties = feature.get("properties") or {}
        candidates = {
            feature.get("id"),
            properties.get("request_id"),
            properties.get("aoi_id"),
        }
        if feature_id in candidates:
            return feature

    raise KeyError(f"фича {feature_id!r} не найдена в FeatureCollection")


def equal_area_crs(geometry: BaseGeometry) -> CRS:
    """Подбирает равновеликую проекцию для геометрии в EPSG:4326.

    Для локальных полигонов — LAEA с центроидом в роли начала координат;
    для крупных/глобальных — глобальная EPSG:6933.
    """
    minx, miny, maxx, maxy = geometry.bounds
    if (maxx - minx) > _MAX_LOCAL_LON_SPAN or (maxy - miny) > _MAX_LOCAL_LAT_SPAN:
        return _GLOBAL_EQUAL_AREA

    centroid = geometry.centroid
    return CRS.from_proj4(
        f"+proj=laea +lat_0={centroid.y} +lon_0={centroid.x} "
        "+datum=WGS84 +units=m +no_defs"
    )


def _transform_geometry(geometry: BaseGeometry, target: CRS, source_crs: CRS | None = None) -> BaseGeometry:
    """Перепроецирует shapely-геометрию из ``source_crs`` в ``target``."""
    source_crs = source_crs if source_crs is not None else CRS.from_epsg(4326)
    transformer = Transformer.from_crs(source_crs, target, always_xy=True)

    def _apply(coords: np.ndarray) -> np.ndarray:
        x, y = transformer.transform(coords[:, 0], coords[:, 1])
        return np.column_stack([x, y])

    return shapely.transform(geometry, _apply)


def polygon_area_ha(polygon: BaseGeometry) -> float:
    """Площадь полигона в гектарах после перепроекции из EPSG:4326 в равновеликую."""
    equal_area = equal_area_crs(polygon)
    projected = _transform_geometry(polygon, equal_area)
    return float(projected.area) / _M2_PER_HA


def pixel_areas_ha(
    transform: Affine,
    shape: tuple[int, int],
    polygon: BaseGeometry,
    *,
    raster_crs: CRS | str = "EPSG:4326",
) -> np.ndarray:
    """Площадь пересечения каждого пикселя растра с полигоном, в гектарах.

    Возвращает массив формы ``shape``: для каждого пикселя — доля его
    площади, попавшая внутрь полигона, в гектарах. Пиксели вне полигона
    равны нулю. Пиксели строятся по ``transform``/``shape`` и
    перепроецируются в равновеликую проекцию полигона; растр при этом не
    читается. ``polygon`` задан в ``raster_crs``.
    """
    height, width = shape
    out = np.zeros((height, width), dtype=float)

    if polygon.is_empty:
        return out

    raster_crs = CRS.from_user_input(raster_crs)

    # Полигон и равновеликая проекция: LAEA выбираем по центроиду в EPSG:4326.
    if raster_crs.equals(CRS.from_epsg(4326)):
        polygon_lonlat = polygon
    else:
        polygon_lonlat = _transform_geometry(polygon, CRS.from_epsg(4326), raster_crs)

    equal_area = equal_area_crs(polygon_lonlat)
    polygon_eq = _transform_geometry(polygon_lonlat, equal_area)

    # Полигон в CRS растра — для отбора пикселей-кандидатов.
    if raster_crs.equals(CRS.from_epsg(4326)):
        polygon_raster = polygon
    else:
        polygon_raster = _transform_geometry(polygon_lonlat, raster_crs)

    window = _candidate_window(transform, shape, polygon_raster.bounds)
    if window is None:
        return out
    row_off, col_off, rows, cols = window

    rows_per_chunk = max(1, _PIXEL_AREA_CHUNK_PIXELS // max(1, cols))
    boundary = polygon_eq.boundary
    row = row_off
    row_end = row_off + rows
    while row < row_end:
        chunk_rows = min(rows_per_chunk, row_end - row)
        coords = _pixel_corners_eq(
            transform, row, col_off, chunk_rows, cols, raster_crs, equal_area
        )
        areas_ha = _chunk_pixel_areas_ha(coords, polygon_eq, boundary)
        out[row : row + chunk_rows, col_off : col_off + cols] = areas_ha.reshape(
            chunk_rows, cols
        )
        row += chunk_rows
    return out


def _chunk_pixel_areas_ha(
    coords: np.ndarray, polygon_eq: BaseGeometry, boundary: BaseGeometry
) -> np.ndarray:
    """Площади пикселей чанка: внутренние без shapely, граничные — точно."""
    count = coords.shape[0]
    if count == 0:
        return np.zeros(0, dtype=float)
    centers = coords.mean(axis=1)
    points = shapely.points(centers[:, 0], centers[:, 1])
    center_inside = shapely.contains_xy(polygon_eq, centers[:, 0], centers[:, 1])
    dist_to_boundary = shapely.distance(points, boundary)
    radius = np.sqrt(
        ((coords - centers[:, None, :]) ** 2).sum(axis=2)
    ).max(axis=1)
    tolerance = 1e-9
    interior = center_inside & (dist_to_boundary > radius + tolerance)
    possibly_intersect = center_inside | (
        dist_to_boundary <= radius + tolerance
    )

    areas_ha = np.zeros(count, dtype=float)
    if np.any(interior):
        inner = coords[interior]
        x = inner[:, :, 0]
        y = inner[:, :, 1]
        next_x = np.roll(x, -1, axis=1)
        next_y = np.roll(y, -1, axis=1)
        areas_ha[interior] = (
            0.5 * np.abs(np.sum(x * next_y - next_x * y, axis=1)) / _M2_PER_HA
        )

    boundary_idx = np.flatnonzero(possibly_intersect & ~interior)
    if boundary_idx.size:
        pixel_polygons = shapely.polygons(coords[boundary_idx])
        intersections = shapely.intersection(pixel_polygons, polygon_eq)
        areas_ha[boundary_idx] = shapely.area(intersections) / _M2_PER_HA
    return areas_ha


def _pixel_area_cache_clear() -> None:
    """Сбрасывает кэш площадей пикселей (тесты/диагностика)."""
    global _PIXEL_AREA_CACHE_BYTES
    with _PIXEL_AREA_CACHE_LOCK:
        _PIXEL_AREA_CACHE.clear()
        _PIXEL_AREA_CACHE_BYTES = 0


def pixel_areas_ha_cached(
    transform: Affine,
    shape: tuple[int, int],
    polygon: BaseGeometry,
    *,
    raster_crs: CRS | str = "EPSG:4326",
) -> np.ndarray:
    """Площади пикселей с ограниченным по байтам кэшем по сетке и полигону.

    Возвращённый массив **нельзя менять на месте**: он общий для всех
    вызовов с той же сеткой/полигоном. Читатели делают новые массивы
    (``np.where``/``np.zeros``) и не мутируют результат.
    """
    global _PIXEL_AREA_CACHE_BYTES
    transform_tuple = tuple(float(value) for value in transform)[:6]
    shape_tuple = (int(shape[0]), int(shape[1]))
    crs_key = str(CRS.from_user_input(raster_crs))
    polygon_digest = hashlib.sha256(polygon.wkb).hexdigest()
    key = (transform_tuple, shape_tuple, polygon_digest, crs_key)
    nbytes = shape_tuple[0] * shape_tuple[1] * 8

    if nbytes <= _PIXEL_AREA_CACHE_MAX_BYTES:
        with _PIXEL_AREA_CACHE_LOCK:
            cached = _PIXEL_AREA_CACHE.get(key)
            if cached is not None:
                _PIXEL_AREA_CACHE.move_to_end(key)
                return cached

    result = pixel_areas_ha(transform, shape, polygon, raster_crs=raster_crs)
    if nbytes > _PIXEL_AREA_CACHE_MAX_BYTES:
        return result

    with _PIXEL_AREA_CACHE_LOCK:
        cached = _PIXEL_AREA_CACHE.get(key)
        if cached is not None:
            _PIXEL_AREA_CACHE.move_to_end(key)
            return cached
        while _PIXEL_AREA_CACHE and (
            len(_PIXEL_AREA_CACHE) >= _PIXEL_AREA_CACHE_MAX_ENTRIES
            or _PIXEL_AREA_CACHE_BYTES + nbytes > _PIXEL_AREA_CACHE_MAX_BYTES
        ):
            _, old = _PIXEL_AREA_CACHE.popitem(last=False)
            _PIXEL_AREA_CACHE_BYTES -= old.nbytes
        _PIXEL_AREA_CACHE[key] = result
        _PIXEL_AREA_CACHE_BYTES += nbytes
    return result


pixel_areas_ha_cached.cache_clear = _pixel_area_cache_clear  # type: ignore[attr-defined]


def _candidate_window(
    transform: Affine,
    shape: tuple[int, int],
    bounds: tuple[float, float, float, float],
) -> tuple[int, int, int, int] | None:
    """Окно пикселей-кандидатов, пересекающихся с bbox полигона (в CRS растра)."""
    height, width = shape
    raw = from_bounds(*bounds, transform=transform)
    row_off = max(0, int(np.floor(raw.row_off)))
    col_off = max(0, int(np.floor(raw.col_off)))
    row_end = min(height, int(np.ceil(raw.row_off + raw.height)))
    col_end = min(width, int(np.ceil(raw.col_off + raw.width)))
    if row_end <= row_off or col_end <= col_off:
        return None
    return row_off, col_off, row_end - row_off, col_end - col_off


def _pixel_corners_eq(
    transform: Affine,
    row_off: int,
    col_off: int,
    rows: int,
    cols: int,
    raster_crs: CRS,
    equal_area: CRS,
) -> np.ndarray:
    """Четыре угла пикселей окна в равновеликой проекции: форма (N, 4, 2)."""
    row_index, col_index = np.meshgrid(
        np.arange(row_off, row_off + rows),
        np.arange(col_off, col_off + cols),
        indexing="ij",
    )
    col_index = col_index.ravel()
    row_index = row_index.ravel()

    corner_offsets = [(0, 0), (1, 0), (1, 1), (0, 1)]
    xs = np.empty((len(corner_offsets), col_index.size))
    ys = np.empty_like(xs)
    for index, (dc, dr) in enumerate(corner_offsets):
        col = col_index + dc
        row = row_index + dr
        xs[index] = transform.c + transform.a * col + transform.b * row
        ys[index] = transform.f + transform.d * col + transform.e * row

    if not raster_crs.equals(equal_area):
        transformer = Transformer.from_crs(raster_crs, equal_area, always_xy=True)
        xs, ys = transformer.transform(xs, ys)

    return np.stack([xs, ys], axis=-1).transpose(1, 0, 2)


def split_by_aoi(
    query_polygon: BaseGeometry,
    aoi_geometries: Mapping[str, BaseGeometry],
) -> list[dict[str, Any]]:
    """Разбивает запрос по участкам AOI.

    Возвращает список частей вида ``{"aoi_id", "area_ha", "geometry"}`` для
    каждого AOI с ненулевым пересечением. ``geometry`` — пересечение в тех же
    координатах, что и входные полигоны (обычно EPSG:4326).
    """
    parts: list[dict[str, Any]] = []
    for aoi_id, aoi_geometry in aoi_geometries.items():
        intersection = shapely.intersection(query_polygon, aoi_geometry)
        if intersection.is_empty:
            continue
        area_ha = polygon_area_ha(intersection)
        if area_ha <= 0.0:
            continue
        parts.append(
            {"aoi_id": aoi_id, "area_ha": area_ha, "geometry": intersection}
        )
    return parts


def polygonal_parts(geometry: BaseGeometry) -> list[BaseGeometry]:
    """Полигональные компоненты геометрии (для ``Polygon``/``MultiPolygon``)."""
    if geometry is None or geometry.is_empty:
        return []
    if geometry.geom_type == "Polygon":
        return [geometry]
    if geometry.geom_type == "MultiPolygon":
        return [part for part in geometry.geoms if not part.is_empty]
    parts: list[BaseGeometry] = []
    for part in shapely.get_parts(geometry):
        if part.is_empty:
            continue
        if part.geom_type == "Polygon":
            parts.append(part)
        elif part.geom_type == "MultiPolygon":
            parts.extend(item for item in part.geoms if not item.is_empty)
    return parts


def leftover_geometries(
    query: BaseGeometry,
    aoi_geometries: Mapping[str, BaseGeometry],
    *,
    min_area_ha: float,
) -> list[BaseGeometry]:
    """Части запроса вне объединения AOI с площадью не меньше ``min_area_ha``.

    Крошечные осколки отбрасываются: они не стоят сетевых вызовов и легко
    возникают из-за погрешности пересечения полигонов.
    """
    if aoi_geometries:
        union = shapely.union_all(list(aoi_geometries.values()))
        leftover = shapely.difference(query, union)
    else:
        leftover = query

    result: list[BaseGeometry] = []
    for part in polygonal_parts(leftover):
        try:
            area = float(polygon_area_ha(part))
        except Exception:  # некорректный осколок — не повод ронять запрос
            continue
        if area < min_area_ha:
            continue
        result.append(part)
    return result

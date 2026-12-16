"""Тесты среза S4: геометрия полигон↔AOI.

Проверяем расчёт площадей в равновеликой проекции, разбиение запроса по
участкам и независимость площади от валидности растровых пикселей.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import rasterio
from shapely.geometry import GeometryCollection, MultiPolygon, Point, Polygon
from shapely.ops import unary_union

from app.core.geometry import (
    leftover_geometries,
    load_polygon,
    pixel_areas_ha,
    polygon_area_ha,
    split_by_aoi,
)

# Эталонная площадь запроса из свойств sample_requests.geojson.
EXPECTED_TRANSFER_HA = 808.8538057537079

# Относительная погрешность сравнения площадей. Совпадение до 1e-3 (0.1%)
# допускает различия между равновеликими проекциями (LAEA/Albers/6933).
REL_TOL = 1e-3


def _load_aoi_geometries(data_dir: Path) -> dict[str, Polygon]:
    """Читает геометрии участков AOI из areas.geojson."""
    raw = json.loads((data_dir / "areas.geojson").read_text(encoding="utf-8"))
    result: dict[str, Polygon] = {}
    for feature in raw["features"]:
        aoi_id = feature["properties"]["aoi_id"]
        result[aoi_id] = load_polygon(feature)
    return result


@pytest.mark.requires_data
def test_check_transfer_01_area(data_dir: Path) -> None:
    """CHECK_TRANSFER_01 из sample_requests.geojson даёт эталонную площадь."""
    polygon = load_polygon(
        data_dir / "sample_requests.geojson", feature_id="CHECK_TRANSFER_01"
    )
    actual = polygon_area_ha(polygon)
    assert actual == pytest.approx(EXPECTED_TRANSFER_HA, rel=REL_TOL)


@pytest.mark.requires_data
def test_cci_pixel_area_is_about_half_hectare(data_dir: Path) -> None:
    """Пиксель CCI на широтах ~59° имеет площадь ≈ 0.5 га.

    Растр CCI хранится в EPSG:4326 с шагом 0.000888...° (~100 м по широте и
    ~55 м по долготе на 56–59°). Поэтому ожидаемая площадь — около 0.5 га;
    допускаем диапазон 0.4–0.6 га с учётом равновеликой перепроекции.
    """
    raster_path = data_dir / "RU_TVER_01" / "CCI_Biomass_2019.tif"
    with rasterio.open(raster_path) as src:
        transform = src.transform
        shape = src.shape
        crs = src.crs

    # Полигон, полностью покрывающий растр: тогда каждый пиксель внутри целиком.
    minx, miny, maxx, maxy = rasterio.transform.array_bounds(shape[0], shape[1], transform)
    pad = 0.001
    cover = Polygon(
        [
            (minx - pad, miny - pad),
            (maxx + pad, miny - pad),
            (maxx + pad, maxy + pad),
            (minx - pad, maxy + pad),
        ]
    )

    areas = pixel_areas_ha(transform, shape, cover, raster_crs=crs)
    assert areas.shape == shape
    mean_area = float(areas.mean())
    assert 0.4 <= mean_area <= 0.6, f"средняя площадь пикселя {mean_area:.4f} га"
    # Внутренние пиксели должны быть заполнены полнее краевых.
    assert areas[1:-1, 1:-1].min() > 0.0


@pytest.mark.requires_data
def test_split_by_aoi_matches_union_intersection(data_dir: Path) -> None:
    """Сумма площадей частей равна площади пересечения с объединением AOI."""
    query = load_polygon(
        data_dir / "sample_requests.geojson", feature_id="CHECK_TRANSFER_01"
    )
    aois = _load_aoi_geometries(data_dir)

    parts = split_by_aoi(query, aois)
    assert parts, "запрос должен пересекаться хотя бы с одним AOI"
    assert {part["aoi_id"] for part in parts} == {"RU_VOLOGDA_02"}

    total = sum(part["area_ha"] for part in parts)
    union = unary_union(list(aois.values()))
    expected = polygon_area_ha(query.intersection(union))
    assert total == pytest.approx(expected, rel=REL_TOL)


@pytest.mark.requires_data
def test_split_ignores_non_intersecting_aoi(data_dir: Path) -> None:
    """Участки без пересечения не попадают в результат."""
    query = load_polygon(
        data_dir / "sample_requests.geojson", feature_id="CHECK_TRANSFER_01"
    )
    aois = _load_aoi_geometries(data_dir)
    parts = split_by_aoi(query, aois)
    assert all(part["area_ha"] > 0 for part in parts)
    assert len(parts) < len(aois)


def _square(lon: float, lat: float, size: float = 0.01) -> Polygon:
    """Квадрат ``size`` × ``size`` градусов на заданной широте/долготе."""
    return Polygon(
        [
            (lon, lat),
            (lon + size, lat),
            (lon + size, lat + size),
            (lon, lat + size),
        ]
    )


def test_leftover_without_aoi_returns_query() -> None:
    """Пустой словарь AOI: весь запрос остаётся «остатком» без обрезки."""
    query = _square(10.0, 0.0)
    parts = leftover_geometries(query, {}, min_area_ha=0.0)

    assert len(parts) == 1
    assert polygon_area_ha(parts[0]) == pytest.approx(
        polygon_area_ha(query), rel=REL_TOL
    )


def test_leftover_multipolygon_is_split_into_parts() -> None:
    """MultiPolygon-запрос вне AOI возвращается отдельными полигонами."""
    query = MultiPolygon([_square(10.0, 0.0), _square(12.0, 0.0)])
    parts = leftover_geometries(query, {}, min_area_ha=0.0)

    assert len(parts) == 2
    assert all(part.geom_type == "Polygon" for part in parts)
    total = sum(polygon_area_ha(part) for part in parts)
    assert total == pytest.approx(polygon_area_ha(query), rel=REL_TOL)


def test_leftover_geometrycollection_keeps_polygons_only() -> None:
    """Из GeometryCollection берутся полигональные компоненты, точки — нет."""
    query = GeometryCollection([_square(10.0, 0.0), Point(10.5, 0.5)])
    parts = leftover_geometries(query, {}, min_area_ha=0.0)

    assert len(parts) == 1
    assert parts[0].geom_type == "Polygon"


def test_leftover_drops_fragments_below_min_area() -> None:
    """Осколки меньше ``min_area_ha`` отбрасываются, крупные сохраняются."""
    big = _square(10.0, 0.0, size=0.01)      # ≈124 га
    small = _square(12.0, 0.0, size=0.001)   # ≈1.2 га
    query = MultiPolygon([big, small])

    parts = leftover_geometries(query, {}, min_area_ha=10.0)

    assert len(parts) == 1
    assert polygon_area_ha(parts[0]) == pytest.approx(
        polygon_area_ha(big), rel=REL_TOL
    )


def test_leftover_with_aoi_excludes_covered_area() -> None:
    """Непустой словарь AOI: покрытая участком площадь исключается из остатка."""
    query = _square(10.0, 0.0)
    covered = _square(10.0, 0.0, size=0.005)  # левая половина запроса по долготе

    parts = leftover_geometries(query, {"AOI": covered}, min_area_ha=0.0)

    assert len(parts) == 1
    expected = polygon_area_ha(query) - polygon_area_ha(covered)
    assert polygon_area_ha(parts[0]) == pytest.approx(expected, rel=REL_TOL)


def test_pixel_area_cache_respects_byte_budget(monkeypatch) -> None:
    """Большой массив не попадает в кэш при превышении бюджета байт."""
    from app.core import geometry
    from app.core.geometry import pixel_areas_ha_cached

    geometry.pixel_areas_ha_cached.cache_clear()
    transform = rasterio.transform.from_origin(10.0, 60.0, 0.01, 0.01)
    polygon = Polygon([(10.0, 59.99), (10.03, 59.99), (10.03, 59.97), (10.0, 59.97)])
    monkeypatch.setattr(geometry, "_PIXEL_AREA_CACHE_MAX_BYTES", 32)

    first = pixel_areas_ha_cached(transform, (4, 4), polygon)
    second = pixel_areas_ha_cached(transform, (4, 4), polygon)

    assert geometry._PIXEL_AREA_CACHE_BYTES == 0
    assert first is not second
    assert (first == second).all()


def test_pixel_area_cache_key_uses_geometry_digest(monkeypatch) -> None:
    """Ключ кэша площадей хранит SHA-256 геометрии, а не её WKB."""
    from app.core import geometry
    from app.core.geometry import pixel_areas_ha_cached

    geometry.pixel_areas_ha_cached.cache_clear()
    transform = rasterio.transform.from_origin(10.0, 60.0, 0.01, 0.01)
    polygon = Polygon([(10.0, 59.99), (10.03, 59.99), (10.03, 59.97), (10.0, 59.97)])
    monkeypatch.setattr(geometry, "_PIXEL_AREA_CACHE_MAX_BYTES", 10**9)
    try:
        pixel_areas_ha_cached(transform, (4, 4), polygon)
        keys = list(geometry._PIXEL_AREA_CACHE)
        assert len(keys) == 1
        assert len(keys[0][2]) == 64
    finally:
        geometry.pixel_areas_ha_cached.cache_clear()


def test_pixel_areas_chunked_matches_full(monkeypatch) -> None:
    """Разбиение окна на чанки не меняет результат по пикселям."""
    from app.core import geometry

    transform = rasterio.transform.from_origin(10.0, 60.0, 0.01, 0.01)
    polygon = Polygon(
        [(10.0, 59.99), (10.03, 59.99), (10.03, 59.97), (10.0, 59.97)]
    )
    full = geometry.pixel_areas_ha(transform, (5, 5), polygon)
    monkeypatch.setattr(geometry, "_PIXEL_AREA_CHUNK_PIXELS", 5)

    chunked = geometry.pixel_areas_ha(transform, (5, 5), polygon)

    assert (full == chunked).all()


def test_area_is_contour_based_not_forest_pixels() -> None:
    """Площадь считается по контуру, без обращения к валидным пикселям леса.

    Квадрат в океане, где заведомо нет растровых данных о лесе, всё равно
    имеет положительную площадь — значит расчёт не опирается на маску данных.
    """
    # Квадрат 0.01° × 0.01° около экватора (~1.1 км × 1.1 км ≈ 124 га).
    square = Polygon([(10.0, 0.0), (10.01, 0.0), (10.01, 0.01), (10.0, 0.01)])
    area = polygon_area_ha(square)
    # Эталон: 0.01° широты ≈ 1113.2 м, 0.01° долготы на экваторе ≈ 1113.2 м;
    # 1.1132 км × 1.1132 км = 1.2392 км² = 123.92 га.
    assert area == pytest.approx(1.1132 * 1.1132 * 100.0, rel=2e-2)

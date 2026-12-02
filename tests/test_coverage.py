"""Тесты реестра покрытия и ``coverage_for_polygon`` (E1, multi-tile).

Сеть не используется: границы тайлов строятся реестром
:mod:`app.core.tiles` и проверяются на ожидаемые значения.
"""

from __future__ import annotations

import json

import pytest
from shapely.geometry import GeometryCollection, MultiPolygon, Polygon, box, shape

from app.core.coverage import (
    PRODUCTS,
    PRODUCTS_BY_SOURCE,
    REGION_BBOX,
    ProductCoverage,
    TileSpec,
    coverage_for_polygon,
    select_tile,
    tiles_for_polygon,
)
from app.core import tiles
from app.core.geometry import polygon_area_ha


def test_registry_has_expected_products_and_region():
    """Реестр содержит три продукта; общий регион — пересечение footprint."""
    assert [product.source_id for product in PRODUCTS] == [
        "CCI_V7",
        "GFC_2025_V113",
        "MODIS_MCD64A1_061",
    ]
    assert REGION_BBOX == (-180.0, -60.0, 180.0, 80.0)
    assert PRODUCTS_BY_SOURCE["CCI_V7"].bounds == (-180.0, -80.0, 180.0, 80.0)
    assert PRODUCTS_BY_SOURCE["GFC_2025_V113"].bounds == (-180.0, -60.0, 180.0, 80.0)
    assert PRODUCTS_BY_SOURCE["MODIS_MCD64A1_061"].bounds == (
        -180.0,
        -90.0,
        180.0,
        90.0,
    )

    for product in PRODUCTS:
        assert product.tiles, f"у продукта {product.source_id} нет тайлов"
        assert product.footprint is not None
        for tile in product.tiles:
            west, south, east, north = tile.bounds
            assert -180.0 <= west < east <= 180.0
            assert -90.0 <= south < north <= 90.0
            assert tile.crs == "EPSG:4326"
            assert tile.roles, f"у тайла {tile.tile_key} нет ролей"


def test_full_coverage_returns_requested_bbox():
    """Полигон внутри одного тайла: без обрезки и предупреждений."""
    polygon = box(32.9, 56.59, 32.98, 56.63)
    result = coverage_for_polygon(polygon)

    assert result.clipped is False
    assert result.requested_bbox == pytest.approx((32.9, 56.59, 32.98, 56.63))
    assert result.effective_bbox == pytest.approx(result.requested_bbox)
    assert result.warnings == ()
    assert [status.available for status in result.products] == [True, True, True]
    assert result.effective_geometry.equals(polygon)


def test_polygon_across_three_cci_tiles_is_fully_covered():
    """Полоса через 3 тайла CCI покрыта целиком и не считается обрезанной."""
    polygon = box(25.0, 55.0, 45.0, 60.0)

    product = PRODUCTS_BY_SOURCE["CCI_V7"]
    assert [tile.tile_key for tile in tiles_for_polygon(product, polygon)] == [
        "N60E020",
        "N60E030",
        "N60E040",
    ]

    result = coverage_for_polygon(polygon)
    assert result.clipped is False
    assert result.warnings == ()
    assert result.effective_geometry.equals(polygon)
    assert result.effective_bbox == pytest.approx((25.0, 55.0, 45.0, 60.0))
    assert all(status.available for status in result.products)


def test_partial_coverage_clips_and_warns_with_areas():
    """Запрос севернее footprint: обрезается по 80° с.ш., есть warning с площадями."""
    polygon = box(28.0, 20.0, 35.0, 90.0)
    result = coverage_for_polygon(polygon)

    assert result.clipped is True
    assert result.effective_bbox == pytest.approx((28.0, 20.0, 35.0, 80.0))

    requested = polygon_area_ha(polygon)
    effective = polygon_area_ha(result.effective_geometry)
    assert 0.0 < effective < requested

    warning = result.warnings[0]
    assert warning.startswith("территория обрезана до покрытия источников:")
    assert f"запрошено {requested:.2f} га" in warning
    assert f"использовано {effective:.2f} га" in warning
    # CCI доступен по effective-геометрии, GFC не покрывает полюс, MODIS глобален.
    assert [status.available for status in result.products] == [True, False, True]
    # «CCI недоступен» не дублируется вместе с предупреждением об обрезке.
    assert (
        "источник CCI_V7 недоступен для запрошенной территории"
        not in result.warnings
    )


def test_outside_coverage_is_empty_and_clipped():
    """Полюс выше 80°: пустая геометрия, нулевой bbox, CCI/GFC недоступны."""
    polygon = box(0.0, 85.0, 10.0, 90.0)
    result = coverage_for_polygon(polygon)

    assert result.clipped is True
    assert result.effective_bbox == (0.0, 0.0, 0.0, 0.0)
    assert result.effective_geometry.is_empty
    assert result.effective_geometry.area == 0.0
    # CCI (80°) и GFC (80°) вне полюса, MODIS покрывает мир до 90°.
    assert [status.available for status in result.products] == [False, False, True]

    assert result.warnings[0].startswith(
        "территория обрезана до покрытия источников:"
    )
    assert "использовано 0.00 га" in result.warnings[0]
    # Обрезка уже сообщает о выходе за CCI — дубль-предупреждения нет.
    assert (
        "источник CCI_V7 недоступен для запрошенной территории"
        not in result.warnings
    )
    assert (
        "источник GFC_2025_V113 недоступен для запрошенной территории"
        in result.warnings
    )


def test_canary_islands_28n_fully_covered():
    """Канары (28° с.ш.) полностью покрыты после перехода к глобальной сетке."""
    polygon = box(-16.0, 27.5, -15.0, 28.5)
    result = coverage_for_polygon(polygon)

    assert result.clipped is False
    assert result.warnings == ()
    assert result.effective_geometry.equals(polygon)
    assert all(status.available for status in result.products)


def test_ocean_polygon_within_footprint_is_available():
    """Точка в океане внутри footprint доступна и не даёт 500/сети."""
    polygon = box(-140.0, 0.0, -139.0, 1.0)
    result = coverage_for_polygon(polygon)

    assert result.clipped is False
    assert result.warnings == ()
    assert result.effective_geometry.equals(polygon)
    assert all(status.available for status in result.products)


def test_world_bbox_clips_only_to_cci_footprint():
    """Мировой bbox: effective — footprint CCI, без 500 и дубля CCI-warning."""
    polygon = box(-180.0, -90.0, 180.0, 90.0)
    result = coverage_for_polygon(polygon)

    assert result.clipped is True
    assert result.effective_bbox == pytest.approx((-180.0, -80.0, 180.0, 80.0))
    assert [status.available for status in result.products] == [True, False, True]
    assert (
        "источник CCI_V7 недоступен для запрошенной территории"
        not in result.warnings
    )


def test_coverage_is_deterministic():
    """Повторный вызов на том же полигоне даёт тот же результат."""
    polygon = box(40.0, 55.0, 43.5, 60.0)
    first = coverage_for_polygon(polygon)
    second = coverage_for_polygon(polygon)
    assert first == second


def test_coverage_accepts_geojson_geometry():
    """Функция принимает GeoJSON, как и обычные модули геометрии."""
    geojson = {
        "type": "Polygon",
        "coordinates": [
            [
                [40.6, 59.4],
                [40.8, 59.4],
                [40.8, 59.5],
                [40.6, 59.5],
                [40.6, 59.4],
            ]
        ],
    }
    result = coverage_for_polygon(geojson)
    assert result.clipped is False
    assert result.requested_bbox == pytest.approx((40.6, 59.4, 40.8, 59.5))


def test_invalid_polygon_rejected():
    """Пустой/нулевой полигон отвергается."""
    with pytest.raises(ValueError):
        coverage_for_polygon(GeometryCollection())
    with pytest.raises(ValueError):
        coverage_for_polygon(box(1.0, 1.0, 1.0, 1.0))


def test_antimeridian_polygon_is_covered_in_two_parts():
    """Полигон через ±180 не теряет территорию: две части, без обрезки."""
    polygon = Polygon(
        [(170.0, 60.0), (-170.0, 60.0), (-170.0, 70.0), (170.0, 70.0)]
    )

    parts = tiles.split_antimeridian(polygon)
    assert len(parts) == 2

    result = coverage_for_polygon(polygon)
    assert result.clipped is False
    assert result.warnings == ()
    assert result.effective_geometry.geom_type == "MultiPolygon"
    assert result.effective_bbox == pytest.approx((-180.0, 60.0, 180.0, 70.0))
    requested = sum(polygon_area_ha(part) for part in parts)
    assert polygon_area_ha(result.effective_geometry) == pytest.approx(
        requested, rel=0.05
    )


def test_aux_product_gap_warns_without_clipping_cci(monkeypatch):
    """Пробел вспомогательного продукта даёт warning, но не обрезает CCI."""
    cci = PRODUCTS_BY_SOURCE["CCI_V7"]
    far_away = ProductCoverage(
        source_id="AUX_GAP",
        product="вспомогательный продукт вне запроса",
        tiles=(
            TileSpec(
                source_id="AUX_GAP",
                tile_key="FAR",
                bounds=(150.0, -60.0, 160.0, -50.0),
                roles=("aux",),
            ),
        ),
    )
    monkeypatch.setattr("app.core.coverage.PRODUCTS", (cci, far_away))

    polygon = box(32.9, 56.59, 32.98, 56.63)
    result = coverage_for_polygon(polygon)

    assert result.clipped is False
    assert result.effective_geometry.equals(polygon)
    statuses = {status.source_id: status.available for status in result.products}
    assert statuses["CCI_V7"] is True
    assert statuses["AUX_GAP"] is False
    assert (
        "источник AUX_GAP недоступен для запрошенной территории"
        in result.warnings
    )


def test_multipolygon_parts_use_own_tiles_without_clipping():
    """Тверь и Вологда в разных тайлах — обе части сохраняются."""
    tver = box(32.91, 56.59, 32.974, 56.63)
    vologda = box(40.66975, 59.43, 40.73375, 59.47)
    polygon = MultiPolygon([tver, vologda])

    result = coverage_for_polygon(polygon)

    assert result.clipped is False
    assert result.warnings == ()
    assert result.effective_geometry.equals(polygon)
    assert result.effective_geometry.intersects(tver)
    assert result.effective_geometry.intersects(vologda)
    assert result.requested_bbox == pytest.approx(
        (32.91, 56.59, 40.73375, 59.47)
    )
    assert result.effective_bbox == pytest.approx((32.91, 56.59, 40.73375, 59.47))
    assert [status.available for status in result.products] == [True, True, True]


def test_region_bbox_is_derived_from_product_bounds():
    """REGION_BBOX — пересечение покрытий продуктов."""
    from app.core.coverage import _intersection_bounds

    expected = _intersection_bounds([product.bounds for product in PRODUCTS])
    assert expected == REGION_BBOX
    assert REGION_BBOX == (-180.0, -60.0, 180.0, 80.0)


def test_compute_region_rejects_disjoint_products():
    """Пустое пересечение продуктов — явная ошибка конфигурации."""
    from app.core.coverage import _compute_region

    left = ProductCoverage(
        source_id="LEFT",
        product="left",
        tiles=(TileSpec(source_id="LEFT", tile_key="L1", bounds=(0.0, 0.0, 10.0, 10.0)),),
    )
    right = ProductCoverage(
        source_id="RIGHT",
        product="right",
        tiles=(
            TileSpec(
                source_id="RIGHT", tile_key="R1", bounds=(20.0, 20.0, 30.0, 30.0)
            ),
        ),
    )
    with pytest.raises(RuntimeError):
        _compute_region([left, right])


def test_tiles_for_polygon_returns_intersecting_tiles():
    """Только пересекающиеся тайлы; порядок реестра сохранён."""
    product = PRODUCTS_BY_SOURCE["CCI_V7"]
    tiles_hit = tiles_for_polygon(product, box(32.9, 56.59, 32.98, 56.63))
    assert [tile.tile_key for tile in tiles_hit] == ["N60E030"]

    tiles_hit = tiles_for_polygon(product, box(30.0, 55.0, 50.0, 60.0))
    assert [tile.tile_key for tile in tiles_hit] == ["N60E030", "N60E040"]


def test_select_tile_returns_single_best_tile():
    """``select_tile`` совместимости: максимум пересечения, детерминизм."""
    product = PRODUCTS_BY_SOURCE["CCI_V7"]

    selected = select_tile(product, box(35.0, 55.0, 50.0, 60.0))
    assert selected is not None
    assert selected.tile_key == "N60E040"

    # Ровно пополам: побеждает лексикографически меньший ключ.
    selected = select_tile(product, box(30.0, 55.0, 50.0, 60.0))
    assert selected is not None
    assert selected.tile_key == "N60E030"

    # Вне footprint CCI (выше 80°) тайлов нет.
    assert select_tile(product, box(0.0, 85.0, 10.0, 90.0)) is None


@pytest.mark.requires_data
def test_all_project_aoi_are_fully_covered(data_dir):
    """Все четыре AOI проекта попадают в покрытие каждого продукта."""
    payload = json.loads((data_dir / "areas.geojson").read_text(encoding="utf-8"))
    assert payload["features"], "в areas.geojson нет фич"

    for feature in payload["features"]:
        properties = feature.get("properties") or {}
        aoi_id = properties.get("aoi_id") or feature.get("id")
        polygon = shape(feature["geometry"])
        result = coverage_for_polygon(polygon)
        assert result.clipped is False, f"{aoi_id}: {result.warnings}"
        assert all(status.available for status in result.products), aoi_id

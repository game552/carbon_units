"""Тесты реестра покрытия и ``coverage_for_polygon`` (E1).

Сеть не используется: границы тайлов закреплены константами и проверяются
на правдоподобие/ожидаемые значения.
"""

from __future__ import annotations

import json

import pytest
from shapely.geometry import GeometryCollection, MultiPolygon, box, shape

from app.core.coverage import (
    PRODUCTS,
    PRODUCTS_BY_SOURCE,
    REGION_BBOX,
    coverage_for_polygon,
    select_tile,
    tiles_for_polygon,
)
from app.core.geometry import polygon_area_ha


def test_registry_has_expected_products_and_region():
    """Реестр содержит три продукта, а регион — пересечение 30–50/50–60."""
    assert [product.source_id for product in PRODUCTS] == [
        "CCI_V7",
        "GFC_2025_V113",
        "MODIS_MCD64A1_061",
    ]
    assert REGION_BBOX == (30.0, 50.0, 50.0, 60.0)
    assert PRODUCTS_BY_SOURCE["CCI_V7"].bounds == (30.0, 50.0, 50.0, 60.0)
    assert PRODUCTS_BY_SOURCE["GFC_2025_V113"].bounds == (30.0, 50.0, 50.0, 60.0)

    for product in PRODUCTS:
        for tile in product.tiles:
            west, south, east, north = tile.bounds
            assert -180.0 <= west < east <= 180.0
            assert -90.0 <= south < north <= 90.0
            assert tile.crs == "EPSG:4326"
            assert tile.roles, f"у тайла {tile.tile_key} нет ролей"


def test_full_coverage_returns_requested_bbox():
    """Полигон внутри региона: без обрезки и предупреждений."""
    polygon = box(32.9, 56.59, 32.98, 56.63)
    result = coverage_for_polygon(polygon)

    assert result.clipped is False
    assert result.requested_bbox == pytest.approx((32.9, 56.59, 32.98, 56.63))
    assert result.effective_bbox == pytest.approx(result.requested_bbox)
    assert result.warnings == ()
    assert [status.available for status in result.products] == [True, True, True]
    assert result.effective_geometry.equals(polygon)


def test_partial_coverage_clips_and_warns_with_areas():
    """Запрос западнее региона: обрезается по 30° в.д., есть warning с площадями."""
    polygon = box(28.0, 55.0, 35.0, 60.0)
    result = coverage_for_polygon(polygon)

    assert result.clipped is True
    assert result.effective_bbox == pytest.approx((30.0, 55.0, 35.0, 60.0))

    requested = polygon_area_ha(polygon)
    effective = polygon_area_ha(result.effective_geometry)
    assert 0.0 < effective < requested

    assert len(result.warnings) == 1
    warning = result.warnings[0]
    assert warning.startswith("территория обрезана до покрытия источников:")
    assert f"запрошено {requested:.2f} га" in warning
    assert f"использовано {effective:.2f} га" in warning
    # Все продукты частично доступны: обрезка идёт по общему региону.
    assert all(status.available for status in result.products)


def test_outside_coverage_is_empty_and_clipped():
    """Запрос вне покрытия: пустая геометрия, нулевой bbox, все источники недоступны."""
    polygon = box(0.0, 0.0, 10.0, 10.0)
    result = coverage_for_polygon(polygon)

    assert result.clipped is True
    assert result.effective_bbox == (0.0, 0.0, 0.0, 0.0)
    assert result.effective_geometry.is_empty
    assert result.effective_geometry.area == 0.0
    assert [status.available for status in result.products] == [False, False, False]

    # Первое предупреждение — обрезка, далее по одному на недоступный источник.
    assert result.warnings[0].startswith(
        "территория обрезана до покрытия источников:"
    )
    assert "использовано 0.00 га" in result.warnings[0]
    unavailable = {
        f"источник {status.source_id} недоступен для запрошенной территории"
        for status in result.products
    }
    assert unavailable.issubset(set(result.warnings))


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


def test_tile_seam_clips_to_selected_tile_and_warns():
    """Стык 40° в.д.: effective — по выбранным тайлам CCI/GFC, есть warning."""
    polygon = box(35.0, 55.0, 45.0, 60.0)
    result = coverage_for_polygon(polygon)

    assert result.clipped is True
    # Выбранные тайлы CCI/GFC покрывают только 30–40° в.д.
    assert result.effective_bbox == pytest.approx((35.0, 55.0, 40.0, 60.0))

    seam = [warning for warning in result.warnings if "стык" in warning]
    assert len(seam) == 2
    cci = next(warning for warning in seam if "CCI_V7" in warning)
    assert "N60E030" in cci
    gfc = next(warning for warning in seam if "GFC_2025_V113" in warning)
    assert "60N_030E" in gfc
    # MODIS-тайлы перекрываются приближёнными bbox, стыка нет.
    assert not any("MODIS" in warning for warning in seam)

    # Предупреждения стабильны при повторе.
    assert coverage_for_polygon(polygon).warnings == result.warnings


def test_tile_seam_inside_single_tile_does_not_warn():
    """Тверь целиком в одном тайле каждого продукта — стыка нет."""
    result = coverage_for_polygon(box(32.9, 56.59, 32.98, 56.63))
    assert result.clipped is False
    assert not any("стык" in warning for warning in result.warnings)


def test_multipolygon_parts_use_own_tiles_without_clipping():
    """M1/M8: Тверь и Вологда лежат в разных тайлах — оба сохраняются.

    Раньше выбор тайла по общему bbox терял Вологду и давал ложный
    ``clipped``; per-part выбор обязан вернуть обе части без стыка.
    """
    tver = box(32.91, 56.59, 32.974, 56.63)
    vologda = box(40.66975, 59.43, 40.73375, 59.47)
    polygon = MultiPolygon([tver, vologda])

    result = coverage_for_polygon(polygon)

    assert result.clipped is False
    assert not any("стык" in warning for warning in result.warnings)
    assert result.effective_geometry.equals(polygon)
    # Каждая часть присутствует в эффективной геометрии своего тайла.
    assert result.effective_geometry.intersects(tver)
    assert result.effective_geometry.intersects(vologda)
    assert result.requested_bbox == pytest.approx(
        (32.91, 56.59, 40.73375, 59.47)
    )
    assert result.effective_bbox == pytest.approx((32.91, 56.59, 40.73375, 59.47))
    assert [status.available for status in result.products] == [True, True, True]


def test_seam_warning_deduplicated_per_part():
    """Стык предупреждает только по конкретной части и не дублируется.

    Обе части пересекают стык CCI/GFC и выбирают один и тот же тайл
    ``N60E030``/``60N_030E`` — на продукт должна остаться одна строка.
    """
    crossing_a = box(35.0, 55.0, 45.0, 57.0)
    crossing_b = box(35.0, 58.0, 45.0, 60.0)
    polygon = MultiPolygon([crossing_a, crossing_b])

    result = coverage_for_polygon(polygon)

    assert result.clipped is True
    seam = [warning for warning in result.warnings if "стык" in warning]
    cci = [warning for warning in seam if "CCI_V7" in warning]
    gfc = [warning for warning in seam if "GFC_2025_V113" in warning]
    assert len(cci) == 1
    assert len(gfc) == 1
    assert "N60E030" in cci[0]
    assert "60N_030E" in gfc[0]
    assert not any("MODIS" in warning for warning in seam)
    # Порядок стабилен при повторе.
    assert coverage_for_polygon(polygon).warnings == result.warnings


def test_region_bbox_is_derived_from_product_bounds():
    """REGION_BBOX — единственный источник истины: пересечение покрытий."""
    from app.core.coverage import _intersection_bounds

    expected = _intersection_bounds([product.bounds for product in PRODUCTS])
    assert expected == REGION_BBOX
    assert REGION_BBOX == (30.0, 50.0, 50.0, 60.0)

    # effective никогда не выходит за REGION_BBOX.
    result = coverage_for_polygon(box(25.0, 45.0, 55.0, 65.0))
    west, south, east, north = result.effective_bbox
    assert REGION_BBOX[0] <= west < east <= REGION_BBOX[2]
    assert REGION_BBOX[1] <= south < north <= REGION_BBOX[3]


def test_compute_region_rejects_disjoint_products():
    """Пустое пересечение продуктов — явная ошибка конфигурации."""
    from app.core.coverage import ProductCoverage, TileSpec, _compute_region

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
    """MVP-выбор тайлов: только пересекающиеся, порядок реестра сохранён."""
    product = PRODUCTS_BY_SOURCE["CCI_V7"]
    # Тверь (32.9° в.д.) попадает в тайл N60E030 и не попадает в N60E040.
    tiles = tiles_for_polygon(product, box(32.9, 56.59, 32.98, 56.63))
    assert [tile.tile_key for tile in tiles] == ["N60E030"]

    # Полоса 30–50° в.д. пересекает оба тайла.
    tiles = tiles_for_polygon(product, box(30.0, 55.0, 50.0, 60.0))
    assert [tile.tile_key for tile in tiles] == ["N60E030", "N60E040"]


def test_select_tile_returns_single_best_tile():
    """MVP «один тайл на продукт»: максимум пересечения, детерминизм при равенстве."""
    product = PRODUCTS_BY_SOURCE["CCI_V7"]

    # Большая часть запроса — в N60E040.
    selected = select_tile(product, box(35.0, 55.0, 50.0, 60.0))
    assert selected is not None
    assert selected.tile_key == "N60E040"

    # Ровно пополам: побеждает лексикографически меньший ключ.
    selected = select_tile(product, box(30.0, 55.0, 50.0, 60.0))
    assert selected is not None
    assert selected.tile_key == "N60E030"

    # Вне покрытия — тайла нет.
    assert select_tile(product, box(0.0, 0.0, 10.0, 10.0)) is None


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

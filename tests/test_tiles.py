"""Тесты реестра тайлов ``app.core.tiles`` (E1).

Сеть не используется: сетки строятся арифметикой, границы проверяются на
правдоподобие и ожидаемые значения имён.
"""

from __future__ import annotations

import pytest
from shapely.geometry import Polygon, box

from app.core import tiles
from app.core.geometry import polygon_area_ha


def test_cci_and_gfc_tile_names_for_hemispheres():
    """Имена тайлов: N/S, E/W и нулевые кромки."""
    assert tiles.cci_tile_key(30.0, 60.0) == "N60E030"
    assert tiles.cci_tile_key(-10.0, 60.0) == "N60W010"
    assert tiles.cci_tile_key(20.0, -10.0) == "S10E020"
    assert tiles.cci_tile_key(-170.0, -70.0) == "S70W170"

    assert tiles.gfc_tile_key(30.0, 60.0) == "60N_030E"
    assert tiles.gfc_tile_key(-10.0, 0.0) == "00N_010W"
    assert tiles.gfc_tile_key(20.0, -10.0) == "10S_020E"
    assert tiles.gfc_tile_key(-170.0, -70.0) == "70S_170W"


def test_cci_grid_returns_all_intersecting_ten_degree_tiles():
    """Полоса 25–45° в.д. и 55–60° с.ш. пересекает три тайла CCI."""
    result = tiles.cci_tiles(25.0, 55.0, 45.0, 60.0)
    assert [tile.tile_key for tile in result] == [
        "N60E020",
        "N60E030",
        "N60E040",
    ]
    for tile in result:
        west, south, east, north = tile.bounds
        assert east - west == pytest.approx(tiles.GRID_DEG)
        assert north - south == pytest.approx(tiles.GRID_DEG)
        assert tile.crs == "EPSG:4326"
        assert tile.roles


def test_gfc_grid_returns_all_intersecting_ten_degree_tiles():
    """Та же полоса для GFC даёт три тайла с обратным порядком имени."""
    result = tiles.gfc_tiles(25.0, 55.0, 45.0, 60.0)
    assert [tile.tile_key for tile in result] == [
        "60N_020E",
        "60N_030E",
        "60N_040E",
    ]


def test_grid_clamped_to_actual_latitude_coverage():
    """Выше 80° с.ш. CCI-тайлов нет: пустой результат, а не N90."""
    assert tiles.cci_tiles(0.0, 80.0, 10.0, 90.0) == ()
    # GFC есть до 50S (южная кромка −60°), но не до 60S.
    assert [t.tile_key for t in tiles.gfc_tiles(0.0, -70.0, 10.0, -50.0)] == [
        "50S_000E"
    ]


def test_grid_order_is_deterministic():
    """Повторный вызов даёт тот же порядок тайлов."""
    first = [t.tile_key for t in tiles.cci_tiles(5.0, 45.0, 65.0, 75.0)]
    second = [t.tile_key for t in tiles.cci_tiles(5.0, 45.0, 65.0, 75.0)]
    assert first == second
    assert first == sorted(first, key=lambda key: key)


def test_modis_is_not_a_fixed_three_tile_list():
    """MODIS-реестр строится по синусоидальной сетке, а не из трёх тайлов."""
    result = tiles.modis_tiles(-180.0, 30.0, 180.0, 80.0)
    assert len(result) > 3
    assert {"h19v03", "h20v03"} <= {tile.tile_key for tile in result}
    for tile in result:
        assert tile.tile_key.startswith("h")
        assert "v" in tile.tile_key


def test_modis_tile_bounds_match_known_reference():
    """bbox h19v03 совпадает с прежними проверенными границами."""
    h19v03 = next(
        tile
        for tile in tiles.modis_tiles(-180.0, 30.0, 180.0, 80.0)
        if tile.tile_key == "h19v03"
    )
    west, south, east, north = h19v03.bounds
    assert (south, north) == (50.0, 60.0)
    assert west == pytest.approx(15.557238, abs=1e-3)
    assert east == pytest.approx(40.0, abs=1e-6)


def test_split_antimeridian_keeps_both_sides_and_area():
    """Полигон через ±180 режется на две части по обе стороны дату-линии."""
    polygon = Polygon([(170.0, 60.0), (-170.0, 60.0), (-170.0, 70.0), (170.0, 70.0)])
    parts = tiles.split_antimeridian(polygon)

    assert len(parts) == 2
    assert tuple(round(value, 6) for value in parts[0].bounds) == (
        -180.0,
        60.0,
        -170.0,
        70.0,
    )
    assert tuple(round(value, 6) for value in parts[1].bounds) == (
        170.0,
        60.0,
        180.0,
        70.0,
    )
    # Площадь двух частей — это узкая полоса 20°, а не «толстый» полигон 340°.
    total = sum(polygon_area_ha(part) for part in parts)
    narrow = polygon_area_ha(box(170.0, 60.0, 180.0, 70.0)) * 2
    assert total == pytest.approx(narrow, rel=0.05)


def test_split_antimeridian_noop_for_regular_polygon():
    """Обычный полигон не режется и не меняется."""
    polygon = box(30.0, 55.0, 40.0, 60.0)
    assert tiles.split_antimeridian(polygon) == [polygon]


def test_wide_polygon_is_not_mistaken_for_dateline():
    """Широкий обычный полигон (-30..180) не режется как дата-линия."""
    polygon = box(-30.0, 50.0, 180.0, 70.0)
    parts = tiles.split_antimeridian(polygon)
    assert len(parts) == 1
    assert parts[0].equals(polygon)


def test_full_world_box_is_not_split():
    """Полный мир (-180..180) остаётся одной геометрией, а не двумя."""
    polygon = box(-180.0, -90.0, 180.0, 90.0)
    parts = tiles.split_antimeridian(polygon)
    assert len(parts) == 1
    assert parts[0].equals(polygon)

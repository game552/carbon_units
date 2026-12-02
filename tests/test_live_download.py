"""Живой smoke сетевого слоя E2a (по умолчанию пропускается).

Запуск: ``RUN_NETWORK_TESTS=1 .venv/Scripts/python.exe -m pytest -q tests/test_live_download.py``.
Материализует крошечный bbox для CCI 2019 и GFC в временный каталог,
проверяет, что файлы открываются и схема совпадает с ожидаемой.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import rasterio
from shapely.geometry import Polygon, box

from app.core import clip, download
from app.core.tiles import split_antimeridian

pytestmark = [
    pytest.mark.requires_network,
    pytest.mark.skipif(
        os.environ.get("RUN_NETWORK_TESTS") != "1",
        reason="живой сетевой тест: задайте RUN_NETWORK_TESTS=1",
    ),
]

# Крошечный участок в Твери (из брифа Epic E2a).
TINY_POLYGON = box(32.95, 56.60, 32.96, 56.61)

# Полигоны у дату-линии, но НЕ пересекающие ±180: каждый лежит на стыке
# двух 10°-тайлов, поэтому требует мозаики из ≥2 тайлов. Восточная сторона
# (+170°E) и западная (−170°W) проверяются отдельно.
DATELINE_EAST_POLYGON = box(169.9, 65.0, 170.1, 65.2)
DATELINE_WEST_POLYGON = box(-170.1, 65.0, -169.9, 65.2)
# Полигон, реально пересекающий ±180 (170°E…−170°W): его нельзя отдать в
# materialize_cci целиком, нужен split_antimeridian.
DATELINE_CROSS_POLYGON = Polygon([[170, 65], [-170, 65], [-170, 65.2], [170, 65.2]])


@pytest.mark.parametrize("scene", ["cci", "gfc"])
def test_live_materialize_tiny_bbox(tmp_path: Path, scene: str):
    """Реальная материализация CCI 2019 / GFC на крошечном bbox."""
    if scene == "cci":
        paths = clip.materialize_cci(
            tmp_path, "RU_TVER_01", TINY_POLYGON, [2019], tile_key="N60E030"
        )
        assert len(paths) == 1
        path = paths[0]
        with rasterio.open(path) as src:
            assert src.count == 2
            assert src.descriptions == ("AGB", "AGB_SD")
    else:
        path = clip.materialize_gfc(
            tmp_path, "RU_TVER_01", TINY_POLYGON, tile_key="60N_030E"
        )
        with rasterio.open(path) as src:
            assert src.count == 3
            assert src.descriptions == ("treecover2000", "lossyear", "datamask")

    assert path.is_file()
    assert path.stat().st_size > 0
    print(f"\n[{scene}] {path} — {path.stat().st_size} байт")

def test_live_multi_tile_materialize_and_modis_search(tmp_path: Path):
    """Реальный стык тайлов CCI/GFC и STAC-поиск MODIS."""
    polygon = box(29.99, 56.60, 30.01, 56.61)
    paths = clip.materialize_cci(tmp_path, "MULTI", polygon, [2019])
    assert len(paths) == 1
    with rasterio.open(paths[0]) as src:
        keys = json.loads(src.tags()["tile_keys"])
        assert len(keys) >= 2, keys

    gfc = clip.materialize_gfc(tmp_path, "MULTI", polygon)
    with rasterio.open(gfc) as src:
        keys = json.loads(src.tags()["tile_keys"])
        assert len(keys) >= 2, keys

    items = download.search_modis_items(
        (29.99, 56.60, 30.01, 56.61), "2021-01-01", "2021-12-31"
    )
    assert items


@pytest.mark.parametrize(
    ("polygon", "cci_keys", "gfc_keys"),
    [
        (DATELINE_EAST_POLYGON, {"N70E160", "N70E170"}, {"70N_160E", "70N_170E"}),
        (DATELINE_WEST_POLYGON, {"N70W180", "N70W170"}, {"70N_180W", "70N_170W"}),
    ],
    ids=["east-170E", "west-170W"],
)
def test_live_dateline_multi_tile(tmp_path: Path, polygon, cci_keys, gfc_keys):
    """W/dateline: CCI и GFC склеивают окна ≥2 тайлов по обе стороны линии.

    Если CEDA перестанет отдавать W-тайлы, тест падает с явным ``TileNotFound``
    и URL, а не пропускается молча (см. ``docs/adr/0002-global-coverage.md``).
    """
    try:
        cci_paths = clip.materialize_cci(
            tmp_path / "cci", "DATELINE", polygon, [2019]
        )
    except download.TileNotFound as exc:
        pytest.fail(f"CEDA не отдала W/dateline-тайл CCI: {exc}")

    assert len(cci_paths) == 1
    with rasterio.open(cci_paths[0]) as src:
        assert src.count == 2
        keys = set(json.loads(src.tags()["tile_keys"]))
    assert keys == cci_keys, keys

    gfc_path = clip.materialize_gfc(tmp_path / "gfc", "DATELINE", polygon)
    with rasterio.open(gfc_path) as src:
        assert src.count == 3
        keys = set(json.loads(src.tags()["tile_keys"]))
    assert keys == gfc_keys, keys


def test_live_dateline_cross_polygon_split(tmp_path: Path):
    """Полигон через ±180 режется и материализуется по частям (не skip).

    Целиком ``materialize_cci`` такой полигон не принимает — это доменная
    ``ValueError`` с подсказкой про ``split_antimeridian``, а не молчаливый
    успех/пропуск.
    """
    parts = split_antimeridian(DATELINE_CROSS_POLYGON)
    assert len(parts) == 2
    assert [round(part.bounds[0], 1) for part in parts] == [-180.0, 170.0]

    with pytest.raises(ValueError, match="±180"):
        clip.materialize_cci(
            tmp_path / "raw", "RAW", DATELINE_CROSS_POLYGON, [2019]
        )

    for index, part in enumerate(parts):
        paths = clip.materialize_cci(
            tmp_path / f"part{index}", f"PART{index}", part, [2019]
        )
        assert len(paths) == 1
        with rasterio.open(paths[0]) as src:
            assert src.count == 2
            assert src.width > 0 and src.height > 0

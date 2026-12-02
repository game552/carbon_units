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
from shapely.geometry import box

from app.core import clip, download

pytestmark = [
    pytest.mark.requires_network,
    pytest.mark.skipif(
        os.environ.get("RUN_NETWORK_TESTS") != "1",
        reason="живой сетевой тест: задайте RUN_NETWORK_TESTS=1",
    ),
]

# Крошечный участок в Твери (из брифа Epic E2a).
TINY_POLYGON = box(32.95, 56.60, 32.96, 56.61)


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

"""Тесты мозаики тайлов E3 (без сети, синтетические GeoTIFF)."""

from __future__ import annotations

import numpy as np
import pytest
import rasterio
from rasterio.transform import Affine

from app.core import mosaic


def _write_raster(
    path,
    array: np.ndarray,
    *,
    transform: Affine,
    descriptions: tuple[str | None, ...],
    dtype: str = "uint16",
):
    """Пишет синтетический GeoTIFF как «окно тайла»."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = np.asarray(array)
    if data.ndim == 2:
        data = data[None]
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=data.shape[2],
        height=data.shape[1],
        count=data.shape[0],
        dtype=dtype,
        crs="EPSG:4326",
        transform=transform,
    ) as dst:
        dst.write(data)
        for index, description in enumerate(descriptions, start=1):
            if description:
                dst.set_band_description(index, description)
    return path


def test_merge_rasters_stitches_adjacent_windows(tmp_path):
    """Два соседних окна 2×2 склеиваются в один GeoTIFF с общим гридом."""
    left = _write_raster(
        tmp_path / "left.tif",
        np.array([[1, 2], [3, 4]], dtype=np.uint16),
        transform=Affine(1.0, 0.0, 0.0, 0.0, -1.0, 2.0),
        descriptions=("value",),
    )
    right = _write_raster(
        tmp_path / "right.tif",
        np.array([[5, 6], [7, 8]], dtype=np.uint16),
        transform=Affine(1.0, 0.0, 2.0, 0.0, -1.0, 2.0),
        descriptions=("value",),
    )

    output = mosaic.merge_rasters(
        [left, right],
        tmp_path / "merged.tif",
        descriptions=("value",),
        dataset_tags={"product": "test"},
        band_tags={1: {"source_url": "https://example/left.tif"}},
        scales=(1.0,),
        offsets=(0.0,),
    )

    with rasterio.open(output) as src:
        assert src.count == 1
        assert src.shape == (2, 4)
        assert src.descriptions == ("value",)
        assert src.dtypes == ("uint16",)
        assert src.bounds == (0.0, 0.0, 4.0, 2.0)
        assert src.tags()["product"] == "test"
        assert src.tags(1)["source_url"] == "https://example/left.tif"
        assert src.scales == (1.0,)
        assert np.array_equal(src.read(1), np.array([[1, 2, 5, 6], [3, 4, 7, 8]]))

    # Атомарная запись не оставляет временных файлов.
    assert not list(tmp_path.glob("*.tmp"))


def test_merge_rasters_multiband_and_bounds(tmp_path):
    """Многоканальное слияние сохраняет порядок каналов и кроет ``bounds``."""
    transform = Affine(1.0, 0.0, 0.0, 0.0, -1.0, 2.0)
    first = _write_raster(
        tmp_path / "first.tif",
        np.array(
            [
                [[1, 2], [3, 4]],
                [[10, 20], [30, 40]],
            ],
            dtype=np.uint8,
        ),
        transform=transform,
        descriptions=("a", "b"),
        dtype="uint8",
    )
    second = _write_raster(
        tmp_path / "second.tif",
        np.array(
            [
                [[5, 6], [7, 8]],
                [[50, 60], [70, 80]],
            ],
            dtype=np.uint8,
        ),
        transform=Affine(1.0, 0.0, 2.0, 0.0, -1.0, 2.0),
        descriptions=("a", "b"),
        dtype="uint8",
    )

    output = mosaic.merge_rasters(
        [first, second],
        tmp_path / "stack.tif",
        bounds=(1.0, 0.0, 3.0, 2.0),
        resolution=1.0,
        descriptions=("a", "b"),
        band_tags={2: {"source_urls": '["https://example/x.tif"]'}},
    )

    with rasterio.open(output) as src:
        assert src.count == 2
        assert src.shape == (2, 2)
        assert src.crs is not None
        assert src.tags(2)["source_urls"] == '["https://example/x.tif"]'
        # Окно (1..3, 0..2): колонки x=1..2 и x=2..3.
        assert np.array_equal(src.read(1), np.array([[2, 5], [4, 7]]))
        assert np.array_equal(src.read(2), np.array([[20, 50], [40, 70]]))


def test_merge_rasters_rejects_empty_and_missing(tmp_path):
    """Пустой список и отсутствующий файл — понятные ошибки."""
    with pytest.raises(ValueError):
        mosaic.merge_rasters([], tmp_path / "out.tif")
    with pytest.raises(FileNotFoundError):
        mosaic.merge_rasters(
            [tmp_path / "missing.tif"], tmp_path / "out.tif"
        )

def test_merge_rasters_rejects_mismatched_grid(tmp_path):
    """Разные transform/разрешение — ошибка, а не молчаливый сдвиг."""
    left = _write_raster(
        tmp_path / "left.tif",
        np.array([[1, 2], [3, 4]], dtype=np.uint16),
        transform=Affine(1.0, 0.0, 0.0, 0.0, -1.0, 2.0),
        descriptions=("value",),
    )
    right = _write_raster(
        tmp_path / "right.tif",
        np.array([[5, 6], [7, 8]], dtype=np.uint16),
        transform=Affine(2.0, 0.0, 2.0, 0.0, -2.0, 2.0),
        descriptions=("value",),
    )
    with pytest.raises(ValueError, match="сетки растров"):
        mosaic.merge_rasters([left, right], tmp_path / "merged.tif")

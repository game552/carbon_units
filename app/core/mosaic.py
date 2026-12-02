"""Мозаика нескольких растровых окон в один GeoTIFF (E3).

Модуль нужен сетевому конвейеру «остатка» вне AOI: произвольный полигон
может пересекать несколько тайлов CCI/GFC, а ``stock``/``changes`` ждут
один файл на год/продукт в текущем layout. Окна тайлов скачиваются по
отдельности (:mod:`app.core.clip`) и склеиваются здесь через
:func:`rasterio.merge.merge`.

Полные тайлы в память не читаются: на вход идут уже обрезанные окна, а
``merge`` работает с ``mem_limit``. Запись результата атомарная — через
:func:`app.core.clip._write_raster` (временный файл + ``os.replace``).
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import numpy as np
import rasterio
from rasterio.merge import merge as _rio_merge

# Лимит памяти на чанк мозаики, МБ (как дефолт rasterio).
_MERGE_MEM_LIMIT_MB = 64

# bbox в EPSG:4326/CRS растров: [west, south, east, north].
Bounds = tuple[float, float, float, float]
Resolution = float | tuple[float, float]


def merge_rasters(
    paths: Sequence[str | os.PathLike[str]],
    output: str | os.PathLike[str],
    *,
    bounds: Bounds | None = None,
    resolution: Resolution | None = None,
    dtype: str | None = None,
    nodata: float | None = None,
    descriptions: Sequence[str | None] | None = None,
    dataset_tags: Mapping[str, str] | None = None,
    band_tags: Mapping[int, Mapping[str, str]] | None = None,
    scales: Sequence[float] | None = None,
    offsets: Sequence[float] | None = None,
) -> Path:
    """Склеивает окна растров в один GeoTIFF и возвращает его путь.

    ``paths`` — уже материализованные окна одного продукта с одинаковым
    CRS/разрешением/числом каналов. ``bounds``/``resolution``/``dtype``/
    ``nodata`` при ``None`` берутся из первого растра. ``descriptions``,
    ``dataset_tags``, ``band_tags``, ``scales``, ``offsets`` записываются в
    итоговый файл через атомарный ``clip._write_raster``.
    """
    sources = [Path(path) for path in paths]
    if not sources:
        raise ValueError("нет растров для мозаики")
    for source in sources:
        if not source.is_file():
            raise FileNotFoundError(f"нет растра для мозаики: {source}")

    with rasterio.open(sources[0]) as first:
        base_crs = first.crs
        base_a, base_b, base_d, base_e = (
            first.transform.a,
            first.transform.b,
            first.transform.d,
            first.transform.e,
        )
        for source in sources[1:]:
            with rasterio.open(source) as src:
                if src.crs != base_crs or not np.allclose(
                    (src.transform.a, src.transform.b, src.transform.d, src.transform.e),
                    (base_a, base_b, base_d, base_e),
                    rtol=0.0,
                    atol=1e-9,
                ):
                    raise ValueError(
                        f"сетки растров не совпадают: {sources[0]} и {source}"
                    )

    out_path = Path(output)
    array, transform = _rio_merge(
        [str(source) for source in sources],
        bounds=bounds,
        res=resolution,
        dtype=dtype,
        nodata=nodata,
        mem_limit=_MERGE_MEM_LIMIT_MB,
    )

    with rasterio.open(sources[0]) as first:
        crs: Any = first.crs
        src_dtype = first.dtypes[0]
        src_nodata = first.nodata
        src_descriptions: tuple[str | None, ...] = first.descriptions

    # Ленивый импорт: clip сам импортирует mosaic, иначе получился бы цикл.
    from app.core import clip

    clip._write_raster(
        out_path,
        array,
        crs=crs,
        transform=transform,
        dtype=str(dtype) if dtype is not None else src_dtype,
        nodata=src_nodata if nodata is None else nodata,
        descriptions=(
            src_descriptions if descriptions is None else descriptions
        ),
        dataset_tags=dataset_tags or {},
        band_tags=band_tags or {},
        scales=scales,
        offsets=offsets,
    )
    return out_path


__all__ = ["merge_rasters"]
"""Общие хелперы для работы с растрами и списками URL.

Один набор функций для ``stock``/``uncertainty``/``changes``/``clip`` и
``remote_part``: отличие ``read_band`` для отсутствующего канала задаётся
явно параметрами ``require``/``error_cls``.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, TypeVar

import numpy as np
import rasterio
from rasterio.windows import Window, from_bounds
from shapely.geometry.base import BaseGeometry

T = TypeVar("T")


def clipped_window(
    src: rasterio.DatasetReader, polygon: BaseGeometry
) -> Window | None:
    """Окно растра по bbox полигона, обрезанное по границам растра.

    Смещения округляются вниз, концы — вверх, чтобы частично попавшие в
    полигон пиксели входили целиком. ``None``, если пересечения нет.
    """
    raw = from_bounds(*polygon.bounds, transform=src.transform)
    row_off = max(0, int(np.floor(raw.row_off)))
    col_off = max(0, int(np.floor(raw.col_off)))
    row_end = min(src.height, int(np.ceil(raw.row_off + raw.height)))
    col_end = min(src.width, int(np.ceil(raw.col_off + raw.width)))
    if row_end <= row_off or col_end <= col_off:
        return None
    return Window(col_off, row_off, col_end - col_off, row_end - row_off)


def read_band(
    src: rasterio.DatasetReader,
    band: int,
    window: Window,
    *,
    require: bool = False,
    error_cls: type[Exception] = ValueError,
) -> np.ndarray:
    """Читает канал окна как float с учётом scale/offset и NoData.

    NoData сравнивается с сырыми значениями (до scale/offset), ноль остаётся
    допустимым. При ``require=False`` отсутствующий канал даёт массив NaN;
    при ``require=True`` поднимается ``error_cls``.
    """
    if src.count < band:
        if require:
            raise error_cls(
                f"нет канала {band} в растре {src.name} (каналов: {src.count})"
            )
        return np.full((int(window.height), int(window.width)), np.nan)
    raw = src.read(band, window=window)
    data = raw.astype(float)
    if src.nodata is not None:
        data = np.where(raw == src.nodata, np.nan, data)
    scale = src.scales[band - 1] if src.scales else 1.0
    offset = src.offsets[band - 1] if src.offsets else 0.0
    return data * scale + offset


def band_source_urls(path: Path, band: int) -> list[str]:
    """URL-ы канала из тега ``source_urls`` (JSON) либо ``source_url``."""
    try:
        with rasterio.open(path) as src:
            tags = src.tags(int(band))
    except rasterio.errors.RasterioIOError:
        return []
    raw = tags.get("source_urls")
    if raw:
        try:
            values = json.loads(raw)
        except (TypeError, ValueError):
            values = None
        if isinstance(values, list):
            return [str(value) for value in values if value]
    url = tags.get("source_url")
    return [str(url)] if url else []


def unique_values(values: Iterable[T]) -> list[T]:
    """Убирает повторы, сохраняя порядок."""
    seen: set[T] = set()
    result: list[T] = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result


def index_by_year(
    series: Iterable[Any] | Mapping[int, Any],
    *,
    prefix: str = "",
    error_cls: type[Exception] = ValueError,
) -> dict[int, Any]:
    """Индексирует годовой ряд по году, отвергая дубли и пустой набор."""
    items = series.values() if isinstance(series, Mapping) else series
    index: dict[int, Any] = {}
    for stock in items:
        if stock.year in index:
            raise error_cls(f"{prefix}год {stock.year} встречается дважды")
        index[stock.year] = stock
    if not index:
        raise error_cls(f"{prefix}пустой годовой ряд")
    return index


__all__ = [
    "band_source_urls",
    "clipped_window",
    "index_by_year",
    "read_band",
    "unique_values",
]

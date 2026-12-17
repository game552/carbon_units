"""Материализация окон растров в layout, ожидаемый ``stock``/``changes`` (E2a).

Модуль читает удалённые COG через :mod:`app.core.download` (окно по bbox
полигона, без скачивания тайла целиком) и пишет локальные GeoTIFF в том же
виде, что и подготовленные вручную клипы ``app/data``:

* CCI — ``{base}/{aoi_key}/CCI_Biomass_{year}.tif``: 2 канала
  ``AGB``/``AGB_SD``, ``uint16``, ``EPSG:4326``, scale=1/offset=0, без NoData;
* GFC — ``{base}/{aoi_key}/GFC_2025_v1_13.tif``: 3 канала
  ``treecover2000``/``lossyear``/``datamask``, ``uint8``, ``EPSG:4326``;
* MODIS — ``{base}/{aoi_key}/MODIS/{item_id}_{asset}.tif``: нативный
  sinusoidal-грид, слои ``Burn_Date``/``Burn_Date_Uncertainty``/``QA``.

``base`` — явный ``data_dir`` или (по умолчанию) ``REQUESTS_DIR``. Имя
``aoi_key`` проверяется :func:`app.core.geometry.validate_aoi_id`, поэтому
выход за каталог невозможен. Писание в ``app/data`` не выполняется.

Провенанс (URL, bbox, SHA-256, размер) пишется в таблицу ``data_fragment``
через :func:`app.db.repository.upsert_data_fragment`, если передана сессия.
Повторный вызов переиспользует валидный файл и не создаёт дублей провенанса.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
import rasterio
from pyproj import CRS, Transformer
from rasterio.windows import Window, from_bounds
from shapely.geometry import box
from shapely.geometry.base import BaseGeometry
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core import catalog, coverage, download, mosaic, settings
from app.core.geometry import load_polygon, validate_aoi_id
from app.core.raster_utils import band_source_urls, unique_values
from app.core.tiles import crosses_antimeridian
from app.db import repository

# Имена и версии продуктов (совпадают с реестром покрытия/каталогом).
CCI_PRODUCT = "ESA CCI Biomass AGB/AGB_SD v7.0"
GFC_PRODUCT = "Hansen GFC lossyear 2025 v1.13"
MODIS_PRODUCT = "MODIS MCD64A1 Burn Date 061"

# Версии продуктов входят в ``request_hash``: смена версии не должна
# переиспользовать старый провенанс/кэш как тот же самый запрос.
CCI_VERSION = "7.0"
GFC_VERSION = "2025-v1.13"
MODIS_VERSION = "061"

# Имена выходных файлов, ожидаемые потребителями (stock.py/changes.py).
GFC_FILENAME = "GFC_2025_v1_13.tif"
MODIS_DIRNAME = "MODIS"

# Порядок каналов стека GFC (совпадает с локальными клипами).
GFC_BAND_ORDER = ("treecover2000", "lossyear", "datamask")

# Номинальные разрешения для провенанса, метров.
CCI_RESOLUTION_M = 100.0
GFC_RESOLUTION_M = 30.0
MODIS_RESOLUTION_M = 463.0

# NoData по ролям MODIS: Burn_Date допускает -1, прочие NoData не задают.
_MODIS_NODATA = {"Burn_Date": -1.0}

# Тип входа для bbox/полигона.
BBox = tuple[float, float, float, float]
GeometryInput = BaseGeometry | Mapping[str, Any] | str | os.PathLike[str] | Sequence[float]

logger = logging.getLogger(__name__)


# ------------------------------- утилиты -------------------------------


def _sha256_file(path: Path) -> tuple[str, int]:
    """SHA-256 и размер файла потоком (с кэшем по stat)."""
    return catalog.sha256_file_with_size(path)


def _resolve_base(data_dir: str | os.PathLike[str] | None) -> Path:
    """Корень вывода: явный ``data_dir`` или ``REQUESTS_DIR``; без обхода."""
    return Path(data_dir) if data_dir is not None else settings.requests_dir()


def _aoi_dir(base: Path, aoi_key: str) -> Path:
    """Каталог AOI с защитой от выхода за пределы ``base``."""
    aoi_key = validate_aoi_id(aoi_key)
    target = (base / aoi_key).resolve()
    root = base.resolve()
    if target != root and root not in target.parents:
        raise ValueError(f"aoi_key {aoi_key!r} выводит за пределы каталога материализации")
    return target


def _as_bbox(source: GeometryInput) -> BBox:
    """Приводит полигон/bbox к ``(west, south, east, north)`` в EPSG:4326."""
    if isinstance(source, (tuple, list)) and len(source) == 4:
        west, south, east, north = (float(value) for value in source)
        return (west, south, east, north)
    if isinstance(source, BaseGeometry):
        polygon = source
    else:
        polygon = load_polygon(source)
    west, south, east, north = (float(value) for value in polygon.bounds)
    return (west, south, east, north)


def _as_geometry(source: GeometryInput) -> BaseGeometry:
    """Приводит вход (bbox/полигон/путь) к ``shapely``-геометрии."""
    if isinstance(source, BaseGeometry):
        return source
    if isinstance(source, (tuple, list)) and len(source) == 4:
        return box(*(float(value) for value in source))
    return load_polygon(source)


def _resolve_tile_keys(
    source_id: str,
    geometry: BaseGeometry,
    explicit: Sequence[str] | None,
    fallback: str,
) -> list[str]:
    """Все тайлы продукта, пересекающие геометрию (или явный список).

    Сеть не используется: тайлы берутся из офлайн-реестра покрытия. Если
    продукт/регион не покрыт, возвращается ``[fallback]``, чтобы не менять
    прежний путь материализации.
    """
    if explicit:
        keys = [str(key) for key in explicit]
    else:
        product = coverage.PRODUCTS_BY_SOURCE.get(source_id)
        keys = (
            [tile.tile_key for tile in coverage.tiles_for_polygon(product, geometry)]
            if product is not None
            else []
        )
    return keys or [fallback]


# Общие URL-хелперы вынесены в raster_utils.
_unique = unique_values
_source_urls = band_source_urls


def _tile_keys_tag(path: Path) -> list[str]:
    """Список ключей тайлов из датасетного тега ``tile_keys``."""
    try:
        with rasterio.open(path) as src:
            raw = src.tags().get("tile_keys")
    except rasterio.errors.RasterioIOError:
        return []
    if not raw:
        return []
    try:
        values = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(values, list):
        return []
    return [str(value) for value in values if value]


def _bbox_tag(path: Path) -> list[float] | None:
    """bbox окна из датасетного тега ``bbox`` (или ``None``)."""
    try:
        with rasterio.open(path) as src:
            raw = src.tags().get("bbox")
    except rasterio.errors.RasterioIOError:
        return None
    if not raw:
        return None
    try:
        values = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(values, list) or len(values) != 4:
        return None
    try:
        return [float(value) for value in values]
    except (TypeError, ValueError):
        return None


def _bbox_matches(path: Path, bbox: BBox) -> bool:
    """Совпадает ли bbox файла с запрошенным (с допуском float)."""
    stored = _bbox_tag(path)
    if stored is None:
        return False
    return bool(np.allclose(stored, [float(value) for value in bbox], atol=1e-9))


def _crs_label(crs: CRS) -> str:
    """Короткая метка CRS для провенанса (EPSG или «MODIS sinusoidal»)."""
    epsg = crs.to_epsg()
    return f"EPSG:{epsg}" if epsg else "MODIS sinusoidal"


def _bbox_in_crs(bbox: BBox, dst_crs: CRS) -> BBox:
    """Перепроецирует bbox (EPSG:4326) в CRS растра по углам и серединам."""
    src = CRS.from_epsg(4326)
    if dst_crs is None or dst_crs.equals(src):
        return bbox
    transformer = Transformer.from_crs(src, dst_crs, always_xy=True)
    west, south, east, north = bbox
    xs: list[float] = []
    ys: list[float] = []
    for lon in (west, (west + east) / 2.0, east):
        for lat in (south, (south + north) / 2.0, north):
            x, y = transformer.transform(lon, lat)
            xs.append(x)
            ys.append(y)
    return (min(xs), min(ys), max(xs), max(ys))


def _window_for_bbox(src: rasterio.DatasetReader, bbox: BBox) -> Window | None:
    """Окно растра, покрывающее bbox (в CRS растра), выровненное по пикселям.

    Смещения округляются вниз, концы — вверх; окно обрезается по границам
    растра. ``None``, если пересечения нет.
    """
    local = _bbox_in_crs(bbox, src.crs)
    raw = from_bounds(*local, transform=src.transform)
    row_off = max(0, int(np.floor(raw.row_off)))
    col_off = max(0, int(np.floor(raw.col_off)))
    row_end = min(src.height, int(np.ceil(raw.row_off + raw.height)))
    col_end = min(src.width, int(np.ceil(raw.col_off + raw.width)))
    if row_end <= row_off or col_end <= col_off:
        return None
    return Window(col_off, row_off, col_end - col_off, row_end - row_off)


def _valid_existing(path: Path) -> bool:
    """Существует ли файл и открывается ли он как растр."""
    if not path.is_file():
        return False
    try:
        with rasterio.open(path):
            return True
    except rasterio.errors.RasterioIOError:
        return False


def _write_raster(
    path: Path,
    array: np.ndarray,
    *,
    crs: Any,
    transform: Any,
    dtype: str,
    nodata: float | None,
    descriptions: Sequence[str | None],
    dataset_tags: Mapping[str, str],
    band_tags: Mapping[int, Mapping[str, str]],
    scales: Sequence[float] | None = None,
    offsets: Sequence[float] | None = None,
) -> None:
    """Пишет GeoTIFF атомарно (временный файл + ``os.replace``)."""
    count, height, width = array.shape
    profile = {
        "driver": "GTiff",
        "width": int(width),
        "height": int(height),
        "count": int(count),
        "dtype": dtype,
        "crs": crs,
        "transform": transform,
        "nodata": nodata,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    os.close(descriptor)
    temp_path = Path(temp_name)
    try:
        with rasterio.open(temp_path, "w", **profile) as dst:
            dst.write(array)
            for index, description in enumerate(descriptions, start=1):
                if description:
                    dst.set_band_description(index, description)
            if scales is not None:
                dst.scales = tuple(float(value) for value in scales)
            if offsets is not None:
                dst.offsets = tuple(float(value) for value in offsets)
            dst.update_tags(**dict(dataset_tags))
            for index, tags in band_tags.items():
                dst.update_tags(int(index), **dict(tags))
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def _request_hash(
    source_id: str,
    tile_key: str,
    role: str,
    bbox: BBox,
    extra: Mapping[str, Any],
) -> str:
    """Детерминированный хеш запроса фрагмента (source/tile/role/bbox/годы)."""
    payload = {
        "source_id": source_id,
        "tile_key": tile_key,
        "role": role,
        "bbox": [round(float(value), 9) for value in bbox],
        **{key: extra[key] for key in sorted(extra)},
    }
    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _provenance_engine(session: Any) -> Engine | None:
    """Движок для отдельной короткой сессии провенанса (или ``None``).

    Для файловой БД провенанс пишется отдельной сессией с немедленным
    коммитом, чтобы не держать write-lock SQLite во время сетевых загрузок.
    In-memory SQLite (StaticPool/одно соединение) остаётся на сессии
    вызывающего кода, иначе тесты и одна общая in-memory БД конфликтуют.
    """
    get_bind = getattr(session, "get_bind", None)
    if not callable(get_bind):
        return None
    bind = get_bind()
    if not isinstance(bind, Engine):
        return None
    url = getattr(bind, "url", None)
    if (
        url is not None
        and url.get_backend_name() == "sqlite"
        and url.database in (None, "", ":memory:")
    ):
        return None
    if isinstance(getattr(bind, "pool", None), StaticPool):
        return None
    return bind


def _write_fragment(
    session: Any,
    *,
    source_id: str,
    product: str,
    role: str,
    url: str,
    tile_key: str,
    bbox: BBox,
    crs: str,
    resolution_m: float,
    path: Path,
    license_accepted: bool,
    request_hash: str,
) -> None:
    """Запись одной строки провенанса в переданной сессии (SAVEPOINT)."""
    if not session.is_active:
        try:
            session.rollback()
        except Exception as exc:
            logger.warning(
                "не удалось восстановить сессию перед записью провенанса: %s", exc
            )
            return
    with session.begin_nested():
        # FK ``data_fragment.source_id → sources.source_id``: без источника
        # вставка невозможна. Источник не создаём — пропускаем провенанс.
        if not repository.source_exists(source_id, session=session):
            logger.warning(
                "источник %s отсутствует в sources: провенанс фрагмента "
                "%s/%s пропущен",
                source_id,
                tile_key,
                role,
            )
            return
        sha256, size_bytes = _sha256_file(path)
        repository.upsert_data_fragment(
            {
                "source_id": source_id,
                "product": product,
                "role": role,
                "url": url,
                "tile_key": tile_key,
                "bbox_west": bbox[0],
                "bbox_south": bbox[1],
                "bbox_east": bbox[2],
                "bbox_north": bbox[3],
                "crs": crs,
                "resolution_m": resolution_m,
                "sha256": sha256,
                "size_bytes": size_bytes,
                "local_path": str(path),
                "status": "ok",
                "license_accepted": license_accepted,
                "request_hash": request_hash,
            },
            session=session,
        )


def _record(
    session: Any,
    *,
    source_id: str,
    product: str,
    role: str,
    url: str,
    tile_key: str,
    bbox: BBox,
    crs: str,
    resolution_m: float,
    path: Path,
    license_accepted: bool,
    request_hash: str,
) -> None:
    """Пишет провенанс фрагмента, если передана сессия.

    Провенанс — вспомогательный слой: его ошибка (в том числе FK на
    отсутствующий ``sources.source_id``) не должна ронять расчёт. Для файловой
    БД запись идёт отдельной короткой сессией с коммитом, чтобы не держать
    write-lock SQLite во время сетевых загрузок; для in-memory — в сессии
    вызывающего кода через SAVEPOINT.
    """
    if session is None:
        return
    # В журнал пишем фактический bbox файла, а не bbox всего запроса.
    try:
        with rasterio.open(path) as src:
            bbox = tuple(float(value) for value in src.bounds)
    except rasterio.errors.RasterioIOError:
        pass
    engine = _provenance_engine(session)
    if engine is not None:
        prov_session = Session(bind=engine, expire_on_commit=False)
        try:
            _write_fragment(
                prov_session,
                source_id=source_id,
                product=product,
                role=role,
                url=url,
                tile_key=tile_key,
                bbox=bbox,
                crs=crs,
                resolution_m=resolution_m,
                path=path,
                license_accepted=license_accepted,
                request_hash=request_hash,
            )
            prov_session.commit()
        except Exception as exc:
            prov_session.rollback()
            logger.warning(
                "провенанс фрагмента %s/%s (%s) пропущен: %s",
                source_id,
                role,
                tile_key,
                exc,
            )
        finally:
            prov_session.close()
        return
    try:
        _write_fragment(
            session,
            source_id=source_id,
            product=product,
            role=role,
            url=url,
            tile_key=tile_key,
            bbox=bbox,
            crs=crs,
            resolution_m=resolution_m,
            path=path,
            license_accepted=license_accepted,
            request_hash=request_hash,
        )
    except Exception as exc:
        # Откат SAVEPOINT уже выполнен: внешняя сессия/расчёт продолжаются.
        logger.warning(
            "провенанс фрагмента %s/%s (%s) пропущен: %s",
            source_id,
            role,
            tile_key,
            exc,
        )


def _check_grid(
    a: rasterio.DatasetReader, b: rasterio.DatasetReader, *, url: str
) -> None:
    """Сверяет сетку двух удалённых слоёв (CRS/transform/shape)."""
    same = (
        a.crs == b.crs
        and a.shape == b.shape
        and np.allclose(tuple(a.transform)[:6], tuple(b.transform)[:6], atol=1e-9)
    )
    if not same:
        raise download.DownloadError(
            f"сетки слоёв не совпадают, нельзя объединить в стек: {url}"
        )


def _read_cci_pair(
    agb_candidates: Sequence[str],
    sd_candidates: Sequence[str],
    bbox: BBox,
    year: int,
) -> tuple[np.ndarray, np.ndarray, Any, Any, str, str, str]:
    """Читает пару AGB/AGB_SD с первого доступного зеркала.

    Возвращает ``(agb, sd, transform, crs, dtype, href_agb, href_sd)``.
    ``LicenseNotAccepted`` не глотается: лицензия не зависит от зеркала.
    """
    last_error: Exception | None = None
    attempts = 0
    not_found = 0
    passes = max(1, settings.download_max_attempts())
    pairs = list(zip(agb_candidates, sd_candidates))
    for pass_index in range(passes):
        pass_not_found = 0
        for href_agb, href_sd in pairs:
            attempts += 1
            try:
                # Таймауты GDAL должны действовать и на чтение окна, не только на open.
                with rasterio.Env(**download.gdal_timeout_env()):
                    with download.open_remote(href_agb) as agb_src:
                        window = _window_for_bbox(agb_src, bbox)
                        if window is None:
                            raise download.DownloadError(
                                f"bbox не пересекается с тайлом CCI за {year}: {href_agb}"
                            )
                        agb = agb_src.read(1, window=window)
                        transform = agb_src.window_transform(window)
                        crs = agb_src.crs
                        dtype = agb_src.dtypes[0]
                        with download.open_remote(href_sd) as sd_src:
                            _check_grid(agb_src, sd_src, url=href_sd)
                            sd = sd_src.read(1, window=window)
                return agb, sd, transform, crs, dtype, href_agb, href_sd
            except (download.LicenseNotAccepted, download.PermanentDownloadError):
                raise
            except (download.DownloadError, rasterio.errors.RasterioIOError) as exc:
                if isinstance(exc, download.TileNotFound):
                    not_found += 1
                    pass_not_found += 1
                last_error = exc
                logger.warning(
                    "CCI %s: зеркало %s не открылось (проход %d/%d): %s",
                    year,
                    href_agb,
                    pass_index + 1,
                    passes,
                    exc,
                )
        if pairs and pass_not_found == len(pairs):
            # Все зеркала дали 404: это «тайла нет», а не временный сбой.
            raise download.TileNotFound(
                f"тайл CCI за {year} не найден (HTTP 404): {last_error}"
            ) from last_error
        if pass_index + 1 >= passes:
            break
        delay = download.retry_delay_seconds(pass_index)
        logger.warning(
            "CCI за %s: все зеркала недоступны, повторный проход через %.1f с",
            year,
            delay,
        )
        time.sleep(delay)
    # Все зеркала дали 404: это «тайла нет», а не общий сетевой сбой.
    if attempts and not_found == attempts:
        raise download.TileNotFound(
            f"тайл CCI за {year} не найден (HTTP 404): {last_error}"
        ) from last_error
    raise download.DownloadError(
        f"все зеркала CCI за {year} недоступны: {last_error}"
    ) from last_error


# ------------------------------- CCI -------------------------------


def _write_cci_clip(
    path: Path,
    *,
    aoi_key: str,
    bbox: BBox,
    year: int,
    array: np.ndarray,
    crs: Any,
    transform: Any,
    dtype: str,
    href_agb: str,
    href_sd: str,
) -> None:
    """Записывает двухканальный GeoTIFF CCI с тегами провенанса."""
    _write_raster(
        path,
        array,
        crs=crs,
        transform=transform,
        dtype=dtype,
        nodata=None,
        descriptions=("AGB", "AGB_SD"),
        dataset_tags={
            "aoi_id": aoi_key,
            "processing": (
                "native-grid rectangular crop; two original variables stacked; "
                "no resampling"
            ),
            "product": "ESA CCI Biomass",
            "product_version": "7.0",
            "source_doi": "10.5285/6429d1aafe1e43b9b414e4a5a7f8b903",
            "temporal_meaning": "annual average estimate, not exact acquisition date",
            "year": str(year),
            "bbox": json.dumps([float(value) for value in bbox]),
            "AREA_OR_POINT": "Area",
        },
        band_tags={
            1: {
                "units": "Mg dry matter ha-1",
                "scale_factor": "1",
                "add_offset": "0",
                "source_url": href_agb,
            },
            2: {
                "units": "Mg dry matter ha-1",
                "scale_factor": "1",
                "add_offset": "0",
                "source_url": href_sd,
            },
        },
        scales=(1.0, 1.0),
        offsets=(0.0, 0.0),
    )


def _download_cci_year(entry: dict[str, Any]) -> tuple[str, str]:
    """Скачивает и записывает один год CCI (для параллельного пула)."""
    agb, sd, transform, crs, dtype, href_agb, href_sd = _read_cci_pair(
        entry["agb_candidates"],
        entry["sd_candidates"],
        entry["bbox"],
        entry["year"],
    )
    _write_cci_clip(
        entry["path"],
        aoi_key=entry["aoi_key"],
        bbox=entry["bbox"],
        year=entry["year"],
        array=np.stack([agb, sd]),
        crs=crs,
        transform=transform,
        dtype=dtype,
        href_agb=href_agb,
        href_sd=href_sd,
    )
    return href_agb, href_sd


def _materialize_cci_one(
    base: Path,
    aoi_key: str,
    bbox: BBox,
    years: Sequence[int],
    *,
    session: Any,
    tile_key: str,
) -> list[Path]:
    """Материализует клипы CCI одного тайла (без диспетчеризации тайлов).

    Несколько отсутствующих лет скачиваются параллельно (``DOWNLOAD_PARALLELISM``);
    провенанс пишется в основную сессию последовательно после загрузки.
    """
    target_dir = _aoi_dir(base, aoi_key)
    used_roles = ("AGB", "AGB_SD")
    entries: list[dict[str, Any]] = []
    for raw_year in years:
        year = int(raw_year)
        path = target_dir / f"CCI_Biomass_{year}.tif"
        agb_candidates = download.href_candidates(
            download.CCI_SOURCE_ID, "AGB", tile_key, years=[year]
        )[0]
        sd_candidates = download.href_candidates(
            download.CCI_SOURCE_ID, "AGB_SD", tile_key, years=[year]
        )[0]
        entries.append(
            {
                "year": year,
                "path": path,
                "aoi_key": aoi_key,
                "bbox": bbox,
                "agb_candidates": agb_candidates,
                "sd_candidates": sd_candidates,
                "existing": _valid_existing(path) and _bbox_matches(path, bbox),
                "href_agb": agb_candidates[0] if agb_candidates else None,
                "href_sd": sd_candidates[0] if sd_candidates else None,
            }
        )

    missing = [entry for entry in entries if not entry["existing"]]
    if missing:
        if not settings.cci_license_accepted():
            raise download.LicenseNotAccepted(
                "лицензия CCI не принята (CCI_LICENSE_ACCEPTED=0)"
            )
        download.ensure_network_enabled()
        workers = max(1, settings.download_parallelism())
        unique_years = len({entry["year"] for entry in missing}) == len(missing)
        if workers > 1 and len(missing) > 1 and unique_years:
            with ThreadPoolExecutor(
                max_workers=min(workers, len(missing)),
                thread_name_prefix="cci-dl",
            ) as pool:
                futures = [
                    pool.submit(_download_cci_year, entry) for entry in missing
                ]
                try:
                    for entry, future in zip(missing, futures):
                        href_agb, href_sd = future.result()
                        entry["href_agb"] = href_agb
                        entry["href_sd"] = href_sd
                except Exception:
                    for future in futures:
                        future.cancel()
                    raise
        else:
            for entry in missing:
                href_agb, href_sd = _download_cci_year(entry)
                entry["href_agb"] = href_agb
                entry["href_sd"] = href_sd

    paths: list[Path] = []
    for entry in entries:
        year = entry["year"]
        path = entry["path"]
        for role, url in zip(
            used_roles, (entry["href_agb"], entry["href_sd"])
        ):
            _record(
                session,
                source_id=download.CCI_SOURCE_ID,
                product=CCI_PRODUCT,
                role=role,
                url=url,
                tile_key=tile_key,
                bbox=bbox,
                crs="EPSG:4326",
                resolution_m=CCI_RESOLUTION_M,
                path=path,
                license_accepted=settings.cci_license_accepted(),
                request_hash=_request_hash(
                    download.CCI_SOURCE_ID,
                    tile_key,
                    role,
                    bbox,
                    {"years": [year], "version": CCI_VERSION},
                ),
            )
        paths.append(path)
    return paths


def _record_existing_cci(
    path: Path,
    year: int,
    bbox: BBox,
    tile_keys: Sequence[str],
    session: Any,
) -> None:
    """Провенанс переиспользованного мозаичного CCI по фактическим URL каналов."""
    if session is None:
        return
    stored = _tile_keys_tag(path) or list(tile_keys)
    for band, role in ((1, "AGB"), (2, "AGB_SD")):
        urls = _source_urls(path, band)
        if not urls:
            urls = [
                download.build_hrefs(
                    download.CCI_SOURCE_ID, role, stored[0], years=[year]
                )[0]
            ]
        for index, url in enumerate(urls):
            _record(
                session,
                source_id=download.CCI_SOURCE_ID,
                product=CCI_PRODUCT,
                role=role,
                url=url,
                tile_key=stored[index] if index < len(stored) else stored[-1],
                bbox=bbox,
                crs="EPSG:4326",
                resolution_m=CCI_RESOLUTION_M,
                path=path,
                license_accepted=settings.cci_license_accepted(),
                request_hash=_request_hash(
                    download.CCI_SOURCE_ID,
                    stored[index] if index < len(stored) else stored[-1],
                    role,
                    bbox,
                    {"years": [year], "version": CCI_VERSION},
                ),
            )


def _merge_cci(
    tile_paths: Sequence[Path],
    final: Path,
    year: int,
    aoi_key: str,
    tile_keys: Sequence[str],
    bbox: BBox,
) -> None:
    """Склеивает окна CCI разных тайлов в один двухканальный GeoTIFF."""
    band_tags: dict[int, dict[str, str]] = {}
    for band in (1, 2):
        urls = _unique(
            [url for path in tile_paths for url in _source_urls(path, band)]
        )
        tags = {"units": "Mg dry matter ha-1", "scale_factor": "1", "add_offset": "0"}
        if urls:
            tags["source_url"] = urls[0]
            tags["source_urls"] = json.dumps(urls, ensure_ascii=False)
        band_tags[band] = tags
    mosaic.merge_rasters(
        tile_paths,
        final,
        descriptions=("AGB", "AGB_SD"),
        dataset_tags={
            "aoi_id": aoi_key,
            "processing": (
                "native-grid window mosaic across intersecting tiles; "
                "two original variables stacked; no resampling"
            ),
            "product": "ESA CCI Biomass",
            "product_version": "7.0",
            "source_doi": "10.5285/6429d1aafe1e43b9b414e4a5a7f8b903",
            "temporal_meaning": "annual average estimate, not exact acquisition date",
            "year": str(year),
            "tile_keys": json.dumps(list(tile_keys), ensure_ascii=False),
            "bbox": json.dumps([float(value) for value in bbox]),
            "AREA_OR_POINT": "Area",
        },
        band_tags=band_tags,
        scales=(1.0, 1.0),
        offsets=(0.0, 0.0),
    )


def _materialize_cci_multi_year(
    base: Path,
    aoi_key: str,
    bbox: BBox,
    year: int,
    tile_keys: Sequence[str],
) -> Path:
    """Материализует CCI одного года по всем тайлам и склеивает мозаику."""
    target_dir = _aoi_dir(base, aoi_key)
    final = target_dir / f"CCI_Biomass_{year}.tif"
    existing_keys = _tile_keys_tag(final) if _valid_existing(final) else None
    if (
        existing_keys
        and set(existing_keys) == set(tile_keys)
        and _bbox_matches(final, bbox)
    ):
        return final
    tiles_base = base / "_tiles"
    tile_paths = [
        _materialize_cci_one(
            tiles_base, key, bbox, [year], session=None, tile_key=key
        )[0]
        for key in tile_keys
    ]
    _merge_cci(tile_paths, final, year, aoi_key, tile_keys, bbox)
    return final


def _materialize_cci_multi(
    base: Path,
    aoi_key: str,
    bbox: BBox,
    years: Sequence[int],
    *,
    session: Any,
    tile_keys: Sequence[str],
) -> list[Path]:
    """Материализует CCI по всем тайлам и склеивает окна по годам.

    Годы с отсутствующими файлами скачиваются параллельно
    (``DOWNLOAD_PARALLELISM``); провенанс пишется в основную сессию
    последовательно после слияния мозаик. CCI обязателен: сбой любого тайла
    пробрасывается, чтобы не считать территорию покрытой частично.
    """
    year_list = [int(year) for year in years]
    workers = max(1, settings.download_parallelism())
    unique_years = len(set(year_list)) == len(year_list)
    results: list[Path] = []
    if workers > 1 and len(year_list) > 1 and unique_years:
        with ThreadPoolExecutor(
            max_workers=min(workers, len(year_list)),
            thread_name_prefix="cci-dl",
        ) as pool:
            futures = [
                pool.submit(
                    _materialize_cci_multi_year,
                    base,
                    aoi_key,
                    bbox,
                    year,
                    tile_keys,
                )
                for year in year_list
            ]
            try:
                for future in futures:
                    results.append(future.result())
            except Exception:
                for future in futures:
                    future.cancel()
                raise
    else:
        for year in year_list:
            results.append(
                _materialize_cci_multi_year(
                    base, aoi_key, bbox, year, tile_keys
                )
            )
    for year, final in zip(year_list, results):
        _record_existing_cci(final, year, bbox, tile_keys, session)
    return results


def materialize_cci(
    data_dir: str | os.PathLike[str] | None,
    aoi_key: str,
    polygon_or_bbox: GeometryInput,
    years: Sequence[int],
    *,
    session: Any = None,
    tile_key: str = "N60E030",
    tile_keys: Sequence[str] | None = None,
) -> list[Path]:
    """Материализует двухканальные клипы CCI за указанные годы.

    Полигон может пересекать несколько тайлов: тогда окна всех тайлов
    скачиваются в ``<base>/_tiles/<tile_key>/`` и склеиваются в один
    ``CCI_Biomass_{year}.tif`` в ``<base>/<aoi_key>/``. Возвращает пути в
    порядке ``years``. Уже существующие валидные файлы переиспользуются
    (сеть не вызывается). При ``CCI_LICENSE_ACCEPTED=0`` или
    ``DOWNLOAD_ENABLED=0`` — соответствующее доменное исключение.
    """
    if not years:
        raise ValueError("пустой список лет CCI")
    base = _resolve_base(data_dir)
    geometry = _as_geometry(polygon_or_bbox)
    if crosses_antimeridian(geometry):
        raise ValueError(
            "полигон через ±180 нужно передавать частями (split_antimeridian)"
        )
    bbox = tuple(float(value) for value in geometry.bounds)
    keys = _resolve_tile_keys(
        download.CCI_SOURCE_ID, geometry, tile_keys, tile_key
    )
    if len(keys) <= 1:
        return _materialize_cci_one(
            base, aoi_key, bbox, years, session=session, tile_key=keys[0]
        )
    return _materialize_cci_multi(
        base, aoi_key, bbox, years, session=session, tile_keys=keys
    )


# ------------------------------- GFC -------------------------------


def _read_gfc_stack(
    bbox: BBox, tile_key: str
) -> tuple[list[np.ndarray], Any, Any, str | None, dict[int, dict[str, str]], list[str]]:
    """Читает стек GFC с первого зеркала, где все три слоя совпали по сетке."""
    role_urls = [
        download.href_candidates(download.GFC_SOURCE_ID, role, tile_key)[0]
        for role in GFC_BAND_ORDER
    ]
    last_error: Exception | None = None
    for index in range(min(len(urls) for urls in role_urls)):
        urls = [candidates[index] for candidates in role_urls]
        try:
            # Таймауты GDAL должны действовать и на чтение окон, не только на open.
            with rasterio.Env(**download.gdal_timeout_env()):
                with download.open_remote(urls[0]) as first:
                    window = _window_for_bbox(first, bbox)
                    if window is None:
                        raise download.DownloadError(
                            f"bbox не пересекается с тайлом GFC {tile_key}"
                        )
                    crs = first.crs
                    transform = first.window_transform(window)
                    dtype = first.dtypes[0]

                arrays: list[np.ndarray] = []
                for role, url in zip(GFC_BAND_ORDER, urls):
                    with download.open_remote(url) as src:
                        local_window = _window_for_bbox(src, bbox)
                        if local_window is None or local_window != window:
                            raise download.DownloadError(
                                f"сетки слоёв GFC не совпадают для роли {role}: {url}"
                            )
                        arrays.append(src.read(1, window=window))
            band_tags = {
                index + 1: {"source_url": url} for index, url in enumerate(urls)
            }
            return arrays, crs, transform, dtype, band_tags, urls
        except (download.LicenseNotAccepted, download.PermanentDownloadError):
            raise
        except (download.DownloadError, rasterio.errors.RasterioIOError) as exc:
            last_error = exc
            continue
    raise download.DownloadError(
        f"все зеркала GFC недоступны: {last_error}"
    ) from last_error


def _materialize_gfc_one(
    base: Path,
    aoi_key: str,
    bbox: BBox,
    *,
    session: Any,
    tile_key: str,
) -> Path:
    """Материализует трёхканальный клип GFC одного тайла."""
    target_dir = _aoi_dir(base, aoi_key)
    path = target_dir / GFC_FILENAME

    if _valid_existing(path) and _bbox_matches(path, bbox):
        for role in GFC_BAND_ORDER:
            url = download.build_hrefs(download.GFC_SOURCE_ID, role, tile_key)[0]
            _record(
                session,
                source_id=download.GFC_SOURCE_ID,
                product=GFC_PRODUCT,
                role=role,
                url=url,
                tile_key=tile_key,
                bbox=bbox,
                crs="EPSG:4326",
                resolution_m=GFC_RESOLUTION_M,
                path=path,
                license_accepted=True,
                request_hash=_request_hash(
                    download.GFC_SOURCE_ID, tile_key, role, bbox,
                    {"version": GFC_VERSION},
                ),
            )
        return path

    download.ensure_network_enabled()

    arrays, crs, transform, dtype, band_tags, urls = _read_gfc_stack(bbox, tile_key)

    array = np.stack(arrays)
    _write_raster(
        path,
        array,
        crs=crs,
        transform=transform,
        dtype=dtype or "uint8",
        nodata=None,
        descriptions=GFC_BAND_ORDER,
        dataset_tags={
            "aoi_id": aoi_key,
            "processing": "native-grid crop and lossless three-band stack; all loss years retained",
            "product": "Hansen GFC",
            "version": "2025-v1.13",
            "bbox": json.dumps([float(value) for value in bbox]),
            "AREA_OR_POINT": "Area",
        },
        band_tags=band_tags,
        scales=(1.0, 1.0, 1.0),
        offsets=(0.0, 0.0, 0.0),
    )

    for role, url in zip(GFC_BAND_ORDER, urls):
        _record(
            session,
            source_id=download.GFC_SOURCE_ID,
            product=GFC_PRODUCT,
            role=role,
            url=url,
            tile_key=tile_key,
            bbox=bbox,
            crs="EPSG:4326",
            resolution_m=GFC_RESOLUTION_M,
            path=path,
            license_accepted=True,
            request_hash=_request_hash(
                download.GFC_SOURCE_ID, tile_key, role, bbox,
                {"version": GFC_VERSION},
            ),
        )
    return path


def _record_existing_gfc(
    path: Path,
    bbox: BBox,
    tile_keys: Sequence[str],
    session: Any,
) -> None:
    """Провенанс переиспользованной мозаики GFC по фактическим URL каналов."""
    if session is None:
        return
    stored = _tile_keys_tag(path) or list(tile_keys)
    for band, role in enumerate(GFC_BAND_ORDER, start=1):
        urls = _source_urls(path, band)
        if not urls:
            urls = [
                download.build_hrefs(download.GFC_SOURCE_ID, role, stored[0])[0]
            ]
        for index, url in enumerate(urls):
            tile_key = stored[index] if index < len(stored) else stored[-1]
            _record(
                session,
                source_id=download.GFC_SOURCE_ID,
                product=GFC_PRODUCT,
                role=role,
                url=url,
                tile_key=tile_key,
                bbox=bbox,
                crs="EPSG:4326",
                resolution_m=GFC_RESOLUTION_M,
                path=path,
                license_accepted=True,
                request_hash=_request_hash(
                    download.GFC_SOURCE_ID, tile_key, role, bbox,
                    {"version": GFC_VERSION},
                ),
            )


def _merge_gfc(
    tile_paths: Sequence[Path],
    final: Path,
    aoi_key: str,
    tile_keys: Sequence[str],
    bbox: BBox,
) -> None:
    """Склеивает окна GFC разных тайлов в один трёхканальный GeoTIFF."""
    band_tags: dict[int, dict[str, str]] = {}
    for band in range(1, len(GFC_BAND_ORDER) + 1):
        urls = _unique(
            [url for path in tile_paths for url in _source_urls(path, band)]
        )
        if urls:
            band_tags[band] = {
                "source_url": urls[0],
                "source_urls": json.dumps(urls, ensure_ascii=False),
            }
    mosaic.merge_rasters(
        tile_paths,
        final,
        descriptions=GFC_BAND_ORDER,
        dataset_tags={
            "aoi_id": aoi_key,
            "processing": (
                "native-grid window mosaic across intersecting tiles; "
                "lossless three-band stack; all loss years retained"
            ),
            "product": "Hansen GFC",
            "version": "2025-v1.13",
            "tile_keys": json.dumps(list(tile_keys), ensure_ascii=False),
            "bbox": json.dumps([float(value) for value in bbox]),
            "AREA_OR_POINT": "Area",
        },
        band_tags=band_tags,
        scales=(1.0, 1.0, 1.0),
        offsets=(0.0, 0.0, 0.0),
    )


def _materialize_gfc_multi(
    base: Path,
    aoi_key: str,
    bbox: BBox,
    *,
    session: Any,
    tile_keys: Sequence[str],
) -> Path:
    """Материализует GFC по всем тайлам и склеивает окна в один стек.

    GFC вспомогательный: сбой тайла пробрасывается сюда, а вызывающий
    (сетевой конвейер) превращает его в предупреждение и продолжает расчёт.
    """
    target_dir = _aoi_dir(base, aoi_key)
    final = target_dir / GFC_FILENAME
    existing_keys = _tile_keys_tag(final) if _valid_existing(final) else None
    if (
        existing_keys
        and set(existing_keys) == set(tile_keys)
        and _bbox_matches(final, bbox)
    ):
        _record_existing_gfc(final, bbox, tile_keys, session)
        return final
    tiles_base = base / "_tiles"
    tile_paths: list[Path] = []
    good_keys: list[str] = []
    for key in tile_keys:
        try:
            tile_paths.append(
                _materialize_gfc_one(
                    tiles_base, key, bbox, session=session, tile_key=key
                )
            )
            good_keys.append(key)
        except Exception as exc:  # GFC вспомогательный: не теряем остальные тайлы
            logger.warning("тайл GFC %s пропущен: %s", key, exc)
    if not tile_paths:
        raise download.DownloadError("ни один тайл GFC не загружен")
    _merge_gfc(tile_paths, final, aoi_key, good_keys, bbox)
    return final


def materialize_gfc(
    data_dir: str | os.PathLike[str] | None,
    aoi_key: str,
    polygon_or_bbox: GeometryInput,
    *,
    session: Any = None,
    tile_key: str = "60N_030E",
    tile_keys: Sequence[str] | None = None,
) -> Path:
    """Материализует трёхканальный клип GFC ``treecover2000/lossyear/datamask``.

    Полигон может пересекать несколько тайлов: окна скачиваются в
    ``<base>/_tiles/<tile_key>/`` и склеиваются в один
    ``GFC_2025_v1_13.tif`` в ``<base>/<aoi_key>/``.
    """
    base = _resolve_base(data_dir)
    geometry = _as_geometry(polygon_or_bbox)
    if crosses_antimeridian(geometry):
        raise ValueError(
            "полигон через ±180 нужно передавать частями (split_antimeridian)"
        )
    bbox = tuple(float(value) for value in geometry.bounds)
    keys = _resolve_tile_keys(
        download.GFC_SOURCE_ID, geometry, tile_keys, tile_key
    )
    if len(keys) <= 1:
        return _materialize_gfc_one(
            base, aoi_key, bbox, session=session, tile_key=keys[0]
        )
    return _materialize_gfc_multi(
        base, aoi_key, bbox, session=session, tile_keys=keys
    )


# ------------------------------- MODIS -------------------------------


def _iso_date(value: Any, *, end: bool) -> str:
    """Нормализует дату/год к ``YYYY-MM-DD`` для STAC ``datetime``."""
    if isinstance(value, bool):
        raise ValueError(f"недопустимая дата MODIS: {value!r}")
    if isinstance(value, int):
        return f"{value}-12-31" if end else f"{value}-01-01"
    if hasattr(value, "isoformat"):
        return value.isoformat()[:10]
    text = str(value).strip().replace("/", "-")
    if len(text) == 4 and text.isdigit():
        return f"{text}-12-31" if end else f"{text}-01-01"
    return text[:10]


_MODIS_ITEM_DATE_RE = re.compile(r"^MCD64A1\.A(\d{4})(\d{3})\.")

# id айтема из удалённого STAC используется как имя файла: только безопасные символы.
_MODIS_ITEM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _modis_item_date(item_id: str) -> date | None:
    """Дата айтема MODIS из ``MCD64A1.A<год><день года>`` (или ``None``)."""
    match = _MODIS_ITEM_DATE_RE.match(str(item_id))
    if match is None:
        return None
    try:
        return date(int(match.group(1)), 1, 1) + timedelta(
            days=int(match.group(2)) - 1
        )
    except ValueError:
        return None


def existing_modis_paths(
    data_dir: str | os.PathLike[str] | None,
    aoi_key: str,
    *,
    bbox: BBox | None = None,
    date_start: str | None = None,
    date_end: str | None = None,
) -> list[Path]:
    """Валидные уже материализованные MODIS-файлы (без обращения к сети).

    Нужны для cache-first режима: файлы прошлого расчёта переиспользуются
    независимо от ``DOWNLOAD_ENABLED``. Если заданы ``date_start``/``date_end``
    (``YYYY-MM-DD``), остаются только файлы айтемов внутри этого окна.
    Возвращает только полные айтемы (``Burn_Date``/``Burn_Date_Uncertainty``/``QA``).
    """
    modis_dir = _aoi_dir(_resolve_base(data_dir), aoi_key) / MODIS_DIRNAME
    if not modis_dir.is_dir():
        return []
    paths = [
        path for path in sorted(modis_dir.glob("*.tif")) if _valid_existing(path)
    ]
    if bbox is not None:
        # Кэш на один AOI может содержать окна другого полигона — сверяем bbox.
        paths = [path for path in paths if _bbox_matches(path, bbox)]
    if date_start is not None or date_end is not None:
        start_date = date.fromisoformat(date_start) if date_start else None
        end_date = date.fromisoformat(date_end) if date_end else None
        filtered: list[Path] = []
        for path in paths:
            item_date = _modis_item_date(path.stem)
            if item_date is None:
                continue
            if start_date is not None and item_date < start_date:
                continue
            if end_date is not None and item_date > end_date:
                continue
            filtered.append(path)
        paths = filtered

    by_item: dict[str, dict[str, Path]] = {}
    for path in paths:
        role = next(
            (
                asset
                for asset in download.MODIS_ASSETS
                if path.stem.endswith("_" + asset)
            ),
            None,
        )
        if role is None:
            continue
        item_id = path.stem[: -(len(role) + 1)]
        by_item.setdefault(item_id, {})[role] = path
    complete: list[Path] = []
    for item_id in sorted(by_item):
        roles = by_item[item_id]
        if all(asset in roles for asset in download.MODIS_ASSETS):
            complete.extend(roles[asset] for asset in download.MODIS_ASSETS)
    return complete


def _record_existing_modis(
    paths: Sequence[Path],
    *,
    aoi_key: str,
    bbox: BBox,
    tile_key: str,
    session: Any,
) -> None:
    """Пишет провенанс переиспользованных MODIS-файлов (best-effort)."""
    for path in paths:
        role = next(
            (
                asset
                for asset in download.MODIS_ASSETS
                if path.stem.endswith("_" + asset)
            ),
            None,
        )
        if role is None:
            continue
        item_id = path.stem[: -(len(role) + 1)]
        item_tile = _modis_item_tile(item_id) or tile_key
        try:
            url = download.build_hrefs(
                download.MODIS_SOURCE_ID, role, tile_key, dates=[item_id]
            )[0]
        except (KeyError, TypeError, ValueError):
            url = ""
        try:
            with rasterio.open(path) as src:
                crs_label = _crs_label(CRS.from_user_input(src.crs))
        except rasterio.errors.RasterioIOError:
            crs_label = "MODIS sinusoidal"
        _record(
            session,
            source_id=download.MODIS_SOURCE_ID,
            product=MODIS_PRODUCT,
            role=role,
            url=url,
            tile_key=item_tile,
            bbox=bbox,
            crs=crs_label,
            resolution_m=MODIS_RESOLUTION_M,
            path=path,
            license_accepted=True,
            request_hash=_request_hash(
                download.MODIS_SOURCE_ID, item_tile, role, bbox,
                {"dates": [item_id], "version": MODIS_VERSION},
            ),
        )


def _modis_item_tile(item_id: str) -> str | None:
    """Тайл ``hHHvVV`` из id айтема MODIS."""
    match = re.search(r"\.(h\d{2}v\d{2})\.", str(item_id))
    return match.group(1) if match else None


def _modis_candidates(item_id: str, asset: str, base_href: str, tile_key: str) -> list[str]:
    """Кандидаты URL ассета: STAC href, затем сконструированный URL."""
    candidates: list[str] = []
    if base_href:
        candidates.append(base_href)
    for href in download.modis_asset_hrefs(item_id, asset, tile_key=tile_key):
        if href not in candidates:
            candidates.append(href)
    return candidates


def _open_asset(href: str):
    """Открывает ассет MODIS: подписанный URL, при сбое — исходный (публичный)."""
    try:
        signed = download.sign_modis(href)
    except download.DownloadError:
        signed = href
    return download.open_remote(signed)


def _read_modis_asset(
    item_id: str,
    asset: str,
    base_href: str,
    tile_key: str,
    bbox: BBox,
    reference: dict[str, Any] | None,
) -> tuple[np.ndarray, Any, Any, str, dict[str, Any], str]:
    """Читает слой MODIS с первого доступного источника.

    ``reference`` (CRS/форма/transform Burn_Date) сверяется для остальных
    слоёв. Возвращает ``(array, transform, crs, dtype, reference, href)``.
    """
    last_error: Exception | None = None
    candidates = _modis_candidates(item_id, asset, base_href, tile_key)
    attempts = 0
    not_found = 0
    for href in candidates:
        attempts += 1
        try:
            with rasterio.Env(**download.gdal_timeout_env()):
                with _open_asset(href) as src:
                    local_window = _window_for_bbox(src, bbox)
                    if local_window is None:
                        raise download.DownloadError(
                            f"слой MODIS {asset} не пересекается с bbox: {href}"
                        )
                    array = src.read(window=local_window)
                    transform = src.window_transform(local_window)
                    crs = src.crs
                    dtype = src.dtypes[0]
                    shape = (int(local_window.height), int(local_window.width))
                    if reference is None:
                        reference = {
                            "crs": crs,
                            "shape": shape,
                            "transform": transform,
                        }
                    elif crs != reference["crs"] or shape != reference["shape"]:
                        raise download.DownloadError(
                            f"сетка MODIS {asset} не совпадает с Burn_Date: {href}"
                        )
                    elif not np.allclose(
                        tuple(transform)[:6],
                        tuple(reference["transform"])[:6],
                        atol=1e-6,
                    ):
                        raise download.DownloadError(
                            f"transform MODIS {asset} не совпадает с Burn_Date: {href}"
                        )
            return array, transform, crs, dtype, reference, href
        except (download.LicenseNotAccepted, download.PermanentDownloadError):
            raise
        except (download.DownloadError, rasterio.errors.RasterioIOError) as exc:
            if isinstance(exc, download.TileNotFound):
                not_found += 1
            last_error = exc
            continue
    # Все источники ассета дали 404: ассет отсутствует, зеркала не помогут.
    if attempts and not_found == attempts:
        raise download.TileNotFound(
            f"ассет MODIS {asset} не найден (HTTP 404): {last_error}"
        ) from last_error
    raise download.DownloadError(
        f"все источники слоя MODIS {asset} недоступны: {last_error}"
    ) from last_error


def materialize_modis(
    data_dir: str | os.PathLike[str] | None,
    aoi_key: str,
    polygon_or_bbox: GeometryInput,
    date_start: Any,
    date_end: Any,
    *,
    session: Any = None,
    tile_key: str = "h20v03",
    max_items: int | None = None,
) -> list[Path]:
    """Материализует окна MODIS (Burn_Date/Uncertainty/QA) в нативном гриде.

    Айтемы ищутся в PC STAC по bbox и диапазону дат; href-ы подписываются
    через :func:`app.core.download.sign_modis`. Слои сохраняются в
    ``{aoi_key}/MODIS/{item_id}_{asset}.tif`` с общей сеткой, поэтому
    проверка сеток в :func:`app.core.changes.modis_burn` проходит.
    ``max_items`` ограничивает число айтемов (сеть/диск): при обрезке
    пишется предупреждение.
    """
    base = _resolve_base(data_dir)
    target_dir = _aoi_dir(base, aoi_key)
    bbox = _as_bbox(polygon_or_bbox)
    start = _iso_date(date_start, end=False)
    end = _iso_date(date_end, end=True)
    if end < start:
        raise ValueError("date_end не может быть раньше date_start")

    # Cache-first: уже материализованные файлы за нужный период
    # переиспользуются без сети независимо от ``DOWNLOAD_ENABLED``.
    existing = existing_modis_paths(
        base, aoi_key, bbox=bbox, date_start=start, date_end=end
    )
    if existing:
        _record_existing_modis(
            existing, aoi_key=aoi_key, bbox=bbox, tile_key=tile_key, session=session
        )
        return existing

    download.ensure_network_enabled()

    items = download.search_modis_items(bbox, start, end)
    if max_items is not None and len(items) > max_items:
        logger.warning(
            "MODIS: айтемов %d больше лимита %d; обрабатываются первые %d",
            len(items),
            max_items,
            max_items,
        )
        items = items[:max_items]
    modis_dir = target_dir / MODIS_DIRNAME
    written: list[Path] = []

    for item in items:
        item_id = str(item.get("id", ""))
        if not _MODIS_ITEM_RE.match(item_id):
            logger.warning("MODIS: пропущен айтем с недопустимым id: %r", item_id)
            continue
        item_tile = _modis_item_tile(item_id) or tile_key
        assets = item.get("assets", {})
        base_hrefs = {
            asset: str((assets.get(asset) or {}).get("href", ""))
            for asset in download.MODIS_ASSETS
        }

        item_paths: list[Path] = []
        reference: dict[str, Any] | None = None
        for asset in download.MODIS_ASSETS:
            path = modis_dir / f"{item_id}_{asset}.tif"
            reused = False
            if _valid_existing(path):
                try:
                    with rasterio.open(path) as src:
                        ex_crs = src.crs
                        ex_transform = src.transform
                        ex_shape = src.shape
                        ex_dtype = src.dtypes[0]
                        ex_href = str(
                            src.tags().get("source_url") or base_hrefs[asset]
                        )
                    grid_ok = reference is None or (
                        ex_crs == reference["crs"]
                        and ex_shape == reference["shape"]
                        and np.allclose(
                            tuple(ex_transform)[:6],
                            tuple(reference["transform"])[:6],
                            atol=1e-6,
                        )
                    )
                    if grid_ok:
                        reused = True
                        crs, transform, dtype, href = (
                            ex_crs,
                            ex_transform,
                            ex_dtype,
                            ex_href,
                        )
                        if reference is None:
                            reference = {
                                "crs": ex_crs,
                                "shape": ex_shape,
                                "transform": ex_transform,
                            }
                except rasterio.errors.RasterioIOError:
                    reused = False

            if not reused:
                array, transform, crs, dtype, reference, href = _read_modis_asset(
                    item_id,
                    asset,
                    base_hrefs[asset],
                    tile_key,
                    bbox,
                    reference,
                )
                _write_raster(
                    path,
                    array,
                    crs=crs,
                    transform=transform,
                    dtype=dtype,
                    nodata=_MODIS_NODATA.get(asset),
                    descriptions=(None,),
                    dataset_tags={
                        "aoi_id": aoi_key,
                        "item_id": item_id,
                        "processing": "native sinusoidal grid crop; no resampling",
                        "source_asset": asset,
                        "source_url": href,
                        "bbox": json.dumps([float(value) for value in bbox]),
                        "tile_key": item_tile,
                        "AREA_OR_POINT": "Area",
                    },
                    band_tags={},
                )

            _record(
                session,
                source_id=download.MODIS_SOURCE_ID,
                product=MODIS_PRODUCT,
                role=asset,
                url=href,
                tile_key=item_tile,
                bbox=bbox,
                crs=_crs_label(CRS.from_user_input(crs)),
                resolution_m=MODIS_RESOLUTION_M,
                path=path,
                license_accepted=True,
                request_hash=_request_hash(
                    download.MODIS_SOURCE_ID, item_tile, asset, bbox,
                    {"dates": [item_id], "version": MODIS_VERSION},
                ),
            )
            item_paths.append(path)
        written.extend(item_paths)

    return written


__all__ = [
    "CCI_VERSION",
    "GFC_FILENAME",
    "GFC_VERSION",
    "MODIS_VERSION",
    "existing_modis_paths",
    "materialize_cci",
    "materialize_gfc",
    "materialize_modis",
]
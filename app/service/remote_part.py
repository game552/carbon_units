"""Сетевой конвейер для «остатка» запроса вне AOI (E2b-2).

Модуль обслуживает часть запроса, не покрытую известными AOI: проверяет
покрытие источников (:func:`app.core.coverage.coverage_for_polygon`),
материализует окна CCI/GFC/MODIS в записываемый каталог
(:mod:`app.core.clip`) и строит базовую линию «на лету»
(:mod:`app.core.baseline_onthefly`). Результат — :class:`RemotePart`,
который ``calculate()`` добавляет к обычным частям AOI.

Сеть и лицензии проверяются флагами :mod:`app.core.settings`
(``DOWNLOAD_ENABLED`` и ``CCI_LICENSE_ACCEPTED``), но только когда нужна
реальная загрузка: готовые валидные файлы прошлого расчёта переиспользуются
(cache-first) без обращения к сети. Любая доменная ошибка конвейера
поднимает :class:`RemotePartError` с коротким безопасным текстом:
``calculate()`` превращает её в предупреждение и продолжает расчёт по
локальным AOI (fallback), а не отдаёт 500.

Если передана SQLAlchemy-сессия, провенанс материализованных фрагментов
пишется в ``data_fragment`` внутри :mod:`app.core.clip`; сам модуль
дополнительно отдаёт ``sources`` отчёта по фактически созданным файлам.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Sequence

import rasterio
from shapely.geometry.base import BaseGeometry
from sqlalchemy.orm import Session

from app.api.schemas.report import SourceInfo
from app.api.schemas.request import CalculateRequest
from app.core import baseline_onthefly, clip, coverage, download, settings
from app.core.catalog import sha256_file
from app.core.changes import DEFAULT_GFC_YEARS
from app.core.geometry import polygon_area_ha, validate_aoi_id
from app.core.params import MethodologyParams
from app.core.redact import dedupe as _dedupe
from app.core.redact import short_reason as _safe
from app.core.report import dedupe_sources
from app.core.tiles import crosses_antimeridian
from app.core.stock import (
    DEFAULT_FIRST_YEAR,
    DEFAULT_LAST_YEAR,
    StockError,
)
from scripts.carbon_units import BaselineError, BaselineTable, Params

# Минимальная площадь синтетической части: крошечные осколки разности
# «запрос минус AOI» отбрасываются, чтобы не запускать конвейер зря.
MIN_REMOTE_AREA_HA = 0.01

# Годы CCI: исторический горизонт и наблюдаемый ряд 2019–2024.
CCI_FIRST_YEAR = DEFAULT_FIRST_YEAR
CCI_LAST_YEAR = DEFAULT_LAST_YEAR

# Годы для вспомогательного слоя MODIS (как у изменений покрова).
MODIS_YEARS = DEFAULT_GFC_YEARS

# Префикс ключа синтетической части и версии продуктов для провенанса.
REMOTE_KEY_PREFIX = "RECT_"
CCI_VERSION = clip.CCI_VERSION
GFC_VERSION = clip.GFC_VERSION
MODIS_VERSION = clip.MODIS_VERSION

logger = logging.getLogger(__name__)

# Имя подкаталога кэша запроса: ``request_hash`` из 16 hex-символов.
_REQUEST_DIR_RE = re.compile(r"^[0-9a-f]{16}$")


class RemotePartError(RuntimeError):
    """Доменная ошибка сетевого конвейера (сеть, лицензия, IO, данные)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class RemotePartUncovered(RemotePartError):
    """Остаток запроса целиком (или почти целиком) вне покрытия источников.

    Несёт площадь нерассчитанной части и предупреждения проверки покрытия,
    чтобы сервис добавил их в отчёт, а не молча терял территорию.
    """

    def __init__(self, area_ha: float, warnings: Sequence[str] = ()):
        reason = (
            "часть запроса вне покрытия источников не рассчитана: "
            f"{float(area_ha):.2f} га"
        )
        super().__init__(reason)
        self.area_ha = float(area_ha)
        self.warnings = list(warnings)


@dataclass
class RemotePart:
    """Готовая синтетическая часть запроса вне AOI.

    ``key`` — валидный ``aoi_id`` вида ``RECT_<hash>``; ``geometry`` —
    эффективная геометрия после обрезки по покрытию источников;
    ``baseline_table`` — таблица базовой линии «на лету» с ключом ``key``.
    """

    key: str
    geometry: BaseGeometry
    area_ha: float
    data_dir: Path
    baseline_table: BaselineTable
    sources: list[SourceInfo] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _as_methodology(params: Params | MethodologyParams) -> MethodologyParams:
    """Приводит параметры методики к ``MethodologyParams``.

    ``calculate()`` хранит годы горизонта и CF в ``MethodologyParams``;
    если справочник недоступен, на вход приходят значения по умолчанию
    :class:`scripts.carbon_units.Params` — годы тогда берутся стандартные.
    """
    if isinstance(params, MethodologyParams):
        return params
    return MethodologyParams(
        cf_agb=params.cf_agb,
        c_to_co2=params.c_to_co2,
        unc_threshold=params.unc_threshold,
        unc_stop_ratio=params.unc_stop_ratio,
        buffer_share=params.buffer_share,
        lk=params.lk,
        price_low=float("nan"),
        price_base=float("nan"),
        price_high=float("nan"),
        history_start_year=2015,
        history_end_year=2019,
        scenario_end_year=2029,
    )


def _tile_key(source_id: str, geometry: BaseGeometry) -> str | None:
    """Ключ тайла продукта для эффективной геометрии (или ``None``)."""
    product = coverage.PRODUCTS_BY_SOURCE.get(source_id)
    if product is None:
        return None
    tile = coverage.select_tile(product, geometry)
    return tile.tile_key if tile is not None else None


def _tile_keys(source_id: str, geometry: BaseGeometry) -> list[str]:
    """Все тайлы продукта, пересекающие эффективную геометрию (E3)."""
    product = coverage.PRODUCTS_BY_SOURCE.get(source_id)
    if product is None:
        return []
    return [tile.tile_key for tile in coverage.tiles_for_polygon(product, geometry)]


def _cci_years(methodology: MethodologyParams) -> list[int]:
    """Годы CCI: исторические средние и наблюдаемый ряд 2019–2024."""
    years = {
        int(methodology.history_start_year),
        int(methodology.history_end_year),
    }
    years.update(range(CCI_FIRST_YEAR, CCI_LAST_YEAR + 1))
    return sorted(years)


def _band_source_urls(path: Path, band: int) -> list[str]:
    """URL-ы канала из тега ``source_urls`` (JSON) либо ``source_url`` (если есть)."""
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


def _unique_urls(urls: Sequence[str]) -> list[str]:
    """Убирает повторы URL, сохраняя порядок."""
    seen: set[str] = set()
    result: list[str] = []
    for url in urls:
        if url in seen:
            continue
        seen.add(url)
        result.append(url)
    return result


def _cci_sources(
    paths: Sequence[Path], tile_keys: Sequence[str], when: date
) -> list[SourceInfo]:
    """Провенанс CCI по фактически материализованным файлам.

    URI берутся из тегов каналов (реально использованные зеркала/тайлы):
    ``source_urls`` — список URL мозаики, ``source_url`` — одиночный файл.
    На каждый фактический URL отдаётся отдельный ``SourceInfo`` (дедуп).
    """
    entries: list[SourceInfo] = []
    for path in paths:
        year = int(Path(path).stem.rsplit("_", 1)[-1])
        digest = sha256_file(path)
        for band, role in ((1, "AGB"), (2, "AGB_SD")):
            urls = _unique_urls(_band_source_urls(Path(path), band))
            if not urls:
                urls = [
                    download.build_hrefs(
                        download.CCI_SOURCE_ID, role, tile_keys[0], years=[year]
                    )[0]
                ]
            for index, href in enumerate(urls):
                tile = tile_keys[index] if index < len(tile_keys) else tile_keys[-1]
                entries.append(
                    SourceInfo(
                        name=(
                            f"{clip.CCI_PRODUCT} {role} {year} "
                            f"[{tile}] (скачано)"
                        ),
                        version=CCI_VERSION,
                        sha256=digest,
                        date=when,
                        uri=href,
                    )
                )
    return entries


def _gfc_sources(
    path: Path, tile_keys: Sequence[str], when: date
) -> list[SourceInfo]:
    """Провенанс GFC по фактически материализованному файлу.

    URI — из тегов каналов (список URL мозаики либо одиночный URL), по
    одному ``SourceInfo`` на фактический URL (дедуп).
    """
    digest = sha256_file(path)
    stored_keys = clip._tile_keys_tag(Path(path)) or list(tile_keys)
    entries: list[SourceInfo] = []
    for band, role in enumerate(clip.GFC_BAND_ORDER, start=1):
        urls = _unique_urls(_band_source_urls(Path(path), band))
        if not urls:
            urls = [
                download.build_hrefs(
                    download.GFC_SOURCE_ID, role, stored_keys[0]
                )[0]
            ]
        for index, href in enumerate(urls):
            tile = stored_keys[index] if index < len(stored_keys) else stored_keys[-1]
            entries.append(
                SourceInfo(
                    name=f"{clip.GFC_PRODUCT} {role} [{tile}] (скачано)",
                    version=GFC_VERSION,
                    sha256=digest,
                    date=when,
                    uri=href,
                )
            )
    return entries


def _gfc_partial_warning(path: Path, tile_keys: Sequence[str]) -> str | None:
    """Предупреждение о неполной мозаике GFC по тегу ``tile_keys`` файла."""
    stored_keys = clip._tile_keys_tag(Path(path))
    if not stored_keys:
        return None
    missing = sorted(set(tile_keys) - set(stored_keys))
    if not missing:
        return None
    return (
        "GFC: не загружены тайлы "
        f"{', '.join(missing)}; слой неполон"
    )


def _modis_sources(
    paths: Sequence[Path], tile_key: str, when: date
) -> list[SourceInfo]:
    """Провенанс MODIS: роль из имени файла, URI — не подписанный ``source_url``.

    В тег ``source_url`` при материализации пишется исходный href из STAC без
    подписи; если тега нет, ``uri`` остаётся ``None`` — подписанные URL в
    отчёт не попадают.
    """
    entries: list[SourceInfo] = []
    for raw_path in paths:
        path = Path(raw_path)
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
        match = re.search(r"\.(h\d{2}v\d{2})\.", item_id)
        item_tile = match.group(1) if match else tile_key
        try:
            with rasterio.open(path) as src:
                uri = src.tags().get("source_url")
        except rasterio.errors.RasterioIOError:
            uri = None
        entries.append(
            SourceInfo(
                name=f"{clip.MODIS_PRODUCT} {role} [{item_tile}] (скачано)",
                version=MODIS_VERSION,
                sha256=sha256_file(path),
                date=when,
                uri=str(uri) if uri else None,
            )
        )
    return entries


def _safe_cache_root(root: Path) -> bool:
    """Отсекает корень ФС и домашний каталог: чистить там опасно и незачем."""
    try:
        resolved = root.resolve()
    except OSError:
        return False
    # Корень диска/ФС (``/``, ``C:\``) не имеет родителя-каталога.
    if resolved.parent == resolved:
        return False
    try:
        home = Path.home().resolve()
    except (OSError, RuntimeError):
        home = None
    if home is not None and resolved == home:
        return False
    return True


def _cleanup_stale_requests(now: float | None = None) -> list[Path]:
    """Best-effort удаляет устаревшие подкаталоги-запросы ``REQUESTS_DIR``.

    Удаляются только каталоги с именем ``request_hash`` (``^[0-9a-f]{16}$``):
    прочие файлы/каталоги и системные/общие корни не трогаются. Ошибки
    файловой системы не поднимаются: очистка кэша не должна ронять расчёт.
    Возвращает список удалённых каталогов (для тестов/логов).
    """
    root = settings.requests_dir()
    if not root.is_dir() or not _safe_cache_root(root):
        return []
    cutoff = (now if now is not None else time.time()) - (
        settings.remote_cache_ttl_days() * 86400.0
    )
    removed: list[Path] = []
    try:
        entries = list(root.iterdir())
    except OSError:
        return []
    for entry in entries:
        try:
            if not entry.is_dir() or _REQUEST_DIR_RE.match(entry.name) is None:
                continue
            if entry.stat().st_mtime >= cutoff:
                continue
            shutil.rmtree(entry)
            removed.append(entry)
        except OSError:
            logger.warning("не удалось удалить устаревший каталог запроса: %s", entry)
    return removed


def _release_write_lock(session: Session | None) -> None:
    """Отпускает SQLite write-lock после материализации (сеть идёт долго)."""
    if session is None:
        return
    try:
        session.commit()
    except Exception as exc:  # провенанс важнее, но расчёт не роняем
        logger.warning("не удалось закоммитить провенанс фрагментов: %s", exc)
        try:
            session.rollback()
        except Exception:
            pass


def prepare_remote_part(
    geometry: BaseGeometry,
    request: CalculateRequest,
    params: Params | MethodologyParams,
    *,
    session: Session | None = None,
    max_area_ha: float | None = None,
    max_tiles: int | None = None,
) -> RemotePart | None:
    """Готовит синтетическую часть вне AOI или возвращает ``None``.

    ``None`` — это только случай, когда исходный остаток сам по себе меньше
    ``MIN_REMOTE_AREA_HA`` (крошечный осколок разности). Если остаток есть, но
    после обрезки по покрытию источников не остаётся территории, поднимается
    :class:`RemotePartUncovered` с площадью нерассчитанной части: сервис
    добавит предупреждение и не потеряет её молча. Прочие доменные ошибки —
    :class:`RemotePartError`; ``calculate()`` ловит их и продолжает расчёт по
    локальным AOI.

    Cache-first: уже материализованные валидные файлы переиспользуются при
    ``DOWNLOAD_ENABLED=0``/``CCI_LICENSE_ACCEPTED=0`` — флаги запрещают только
    реальную загрузку (проверки живут в :mod:`app.core.download`/``clip``).
    """
    if geometry is None or geometry.is_empty:
        return None
    if crosses_antimeridian(geometry):
        raise RemotePartError(
            "полигон через ±180 нужно передавать частями (split_antimeridian)"
        )

    try:
        requested_area = float(polygon_area_ha(geometry))
    except Exception as exc:
        raise RemotePartError(
            _safe(f"не удалось посчитать площадь остатка: {exc}")
        ) from exc
    if requested_area < MIN_REMOTE_AREA_HA:
        return None

    try:
        cover = coverage.coverage_for_polygon(geometry)
    except Exception as exc:  # некорректная геометрия — причина, а не 500
        raise RemotePartError(_safe(f"не удалось проверить покрытие: {exc}")) from exc

    effective = cover.effective_geometry
    if effective is None or effective.is_empty:
        raise RemotePartUncovered(requested_area, cover.warnings)
    try:
        area_ha = float(polygon_area_ha(effective))
    except Exception as exc:
        raise RemotePartError(
            _safe(f"не удалось посчитать площадь остатка: {exc}")
        ) from exc
    if area_ha < MIN_REMOTE_AREA_HA:
        raise RemotePartUncovered(requested_area, cover.warnings)

    # Защита от тяжёлого запроса: слишком большая часть остатка.
    area_limit = settings.remote_max_area_ha() if max_area_ha is None else max_area_ha
    if requested_area > area_limit:
        raise RemotePartError(
            "площадь остатка вне AOI "
            f"{requested_area:.2f} га превышает лимит "
            f"{area_limit:g} га (REMOTE_MAX_AREA_HA или async-лимит)"
        )
    tile_limit = settings.remote_max_tiles() if max_tiles is None else int(max_tiles)

    # Ключ совместим с validate_aoi_id: RECT_ + 12 hex-символов.
    key = REMOTE_KEY_PREFIX + hashlib.sha256(
        effective.wkb_hex.encode("utf-8")
    ).hexdigest()[:12]
    validate_aoi_id(key)

    methodology = _as_methodology(params)
    cf = float(methodology.cf_agb)
    bbox = tuple(float(value) for value in effective.bounds)
    request_hash = hashlib.sha256(
        "|".join(
            (
                key,
                repr(bbox),
                f"{request.year_start}-{request.year_end}",
                repr(cf),
                CCI_VERSION,
                GFC_VERSION,
                MODIS_VERSION,
            )
        ).encode("utf-8")
    ).hexdigest()[:16]

    # Cache-first: ранних проверок сети/лицензии здесь нет. Сначала пытаемся
    # материализовать/переиспользовать уже готовые валидные файлы; сеть и
    # флаги проверяются в download/materialize только при реальной загрузке.
    # Best-effort очистка старого кэша запросов (не роняет расчёт).
    _cleanup_stale_requests()

    data_dir = settings.requests_dir() / request_hash
    data_dir.mkdir(parents=True, exist_ok=True)

    warnings: list[str] = list(cover.warnings)
    sources: list[SourceInfo] = []
    when = datetime.now(timezone.utc).date()

    # CCI обязателен: из него строятся и запас, и базовая линия.
    # Полигон может пересекать несколько тайлов — материализуются все,
    # окна склеиваются в один файл на год (clip сам находит тайлы).
    cci_tiles = _tile_keys(download.CCI_SOURCE_ID, effective)
    if not cci_tiles:
        raise RemotePartError("CCI: для эффективной территории нет тайлов")
    if len(cci_tiles) > tile_limit:
        raise RemotePartError(
            f"CCI: частей {len(cci_tiles)} больше лимита тайлов {tile_limit}"
        )
    try:
        cci_paths = clip.materialize_cci(
            data_dir,
            key,
            effective,
            _cci_years(methodology),
            session=session,
            tile_key=cci_tiles[0],
        )
    except download.TileNotFound as exc:
        # CCI обязателен: нет тайла — доменная ошибка с понятной причиной,
        # а не 500. Негативный результат не кэшируется (пишутся только файлы).
        raise RemotePartError(
            _safe(f"CCI: тайл не найден (HTTP 404): {exc}")
        ) from exc
    except Exception as exc:
        raise RemotePartError(
            _safe(f"не удалось скачать CCI: {exc}")
        ) from exc
    # Провенанс — best-effort: сбой хэширования не должен рушить готовую часть.
    try:
        sources.extend(_cci_sources(cci_paths, cci_tiles, when))
    except Exception as exc:
        warnings.append(_safe(f"провенанс CCI недоступен: {exc}"))
    _release_write_lock(session)

    # GFC — вспомогательный слой изменений: его сбой не рушит расчёт.
    gfc_tiles = _tile_keys(download.GFC_SOURCE_ID, effective)
    if not gfc_tiles:
        warnings.append("GFC: для территории нет тайлов; слой не загружен")
    elif len(gfc_tiles) > tile_limit:
        warnings.append(
            f"GFC: частей {len(gfc_tiles)} больше лимита тайлов {tile_limit}; "
            "слой не загружен"
        )
        gfc_tiles = []
    if gfc_tiles:
        try:
            gfc_path = clip.materialize_gfc(
                data_dir,
                key,
                effective,
                session=session,
                tile_key=gfc_tiles[0],
                tile_keys=gfc_tiles,
            )
        except Exception as exc:
            warnings.append(_safe(f"слой GFC недоступен: {exc}"))
        else:
            partial_warning = _gfc_partial_warning(gfc_path, gfc_tiles)
            if partial_warning:
                warnings.append(partial_warning)
            try:
                sources.extend(_gfc_sources(gfc_path, gfc_tiles, when))
            except Exception as exc:
                warnings.append(_safe(f"провенанс GFC недоступен: {exc}"))
    _release_write_lock(session)

    # MODIS — тоже вспомогательный и с ограниченным окном годов.
    if MODIS_YEARS:
        modis_tile = _tile_key(download.MODIS_SOURCE_ID, effective)
        if modis_tile is None:
            warnings.append("MODIS: для территории нет тайлов; слой не загружен")
        else:
            try:
                modis_paths = clip.materialize_modis(
                    data_dir,
                    key,
                    effective,
                    min(MODIS_YEARS),
                    max(MODIS_YEARS),
                    session=session,
                    tile_key=modis_tile,
                    max_items=max_tiles or settings.remote_max_tiles(),
                )
            except Exception as exc:
                warnings.append(_safe(f"слой MODIS недоступен: {exc}"))
            else:
                try:
                    sources.extend(_modis_sources(modis_paths, modis_tile, when))
                except Exception as exc:
                    warnings.append(_safe(f"провенанс MODIS недоступен: {exc}"))
    _release_write_lock(session)

    # Базовая линия «на лету» по скачанным CCI.
    try:
        table, _metadata = baseline_onthefly.baseline_table_with_metadata(
            data_dir,
            key,
            effective,
            methodology,
            scenario_end=request.year_end,
        )
    except (
        StockError,
        BaselineError,
        OSError,
        rasterio.errors.RasterioError,
        ValueError,
    ) as exc:
        raise RemotePartError(
            _safe(f"базовая линия для территории вне AOI недоступна: {exc}")
        ) from exc

    return RemotePart(
        key=key,
        geometry=effective,
        area_ha=area_ha,
        data_dir=data_dir,
        baseline_table=table,
        sources=dedupe_sources(sources),
        warnings=_dedupe(warnings),
    )


__all__ = [
    "MIN_REMOTE_AREA_HA",
    "RemotePart",
    "RemotePartError",
    "RemotePartUncovered",
    "prepare_remote_part",
]

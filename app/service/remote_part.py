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
import logging
import re
import shutil
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Sequence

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

# Резервные ключи тайлов, если геометрия не пересекает реестр покрытия.
DEFAULT_CCI_TILE = "N60E030"
DEFAULT_GFC_TILE = "60N_030E"
DEFAULT_MODIS_TILE = "h20v03"

logger = logging.getLogger(__name__)

# Абсолютные пути в текстах исключений не должны попадать в отчёт.
_WINDOWS_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s;,'\"()]+")
_POSIX_PATH_RE = re.compile(r"(?<![:/\w])/(?:[^\s;,'\"()]+/)+[^\s;,'\"()]+")
# Подпись/SAS в query удалённого URL не должна попадать в отчёт.
_URL_QUERY_RE = re.compile(r"(?P<base>https?://[^\s\"'<>?]+)\?[^\s\"'<>]*")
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


def _basename(match: re.Match[str]) -> str:
    """Оставляет от абсолютного пути только имя файла."""
    value = match.group(0).rstrip(".,:;")
    try:
        name = Path(value).name
    except (OSError, ValueError):
        return value
    return name or value


def _mask_query(text: str) -> str:
    """Маскирует query у http(s)-URL: ``?...`` → ``?…`` (без SAS/подписи)."""
    return _URL_QUERY_RE.sub(r"\g<base>?…", text)


def _safe(text: str) -> str:
    """Короткий безопасный текст причины: без путей и подписанных query."""
    shortened = _WINDOWS_PATH_RE.sub(_basename, str(text))
    shortened = _POSIX_PATH_RE.sub(_basename, shortened)
    return _mask_query(shortened)


def _dedupe(values: Sequence[str]) -> list[str]:
    """Стабильная дедупликация строк с сохранением порядка."""
    return list(dict.fromkeys(value for value in values if value))


def _dedupe_sources(values: Sequence[SourceInfo]) -> list[SourceInfo]:
    """Дедупликация источников по (name, version, sha256, date)."""
    result: list[SourceInfo] = []
    seen: set[tuple[str, str, str, date]] = set()
    for source in values:
        key = (source.name, source.version, source.sha256.lower(), source.date)
        if key in seen:
            continue
        seen.add(key)
        result.append(source)
    return result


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


def _tile_key(source_id: str, geometry: BaseGeometry, fallback: str) -> str:
    """Ключ тайла продукта для эффективной геометрии (MVP-выбор)."""
    product = coverage.PRODUCTS_BY_SOURCE.get(source_id)
    if product is None:
        return fallback
    tile = coverage.select_tile(product, geometry)
    return tile.tile_key if tile is not None else fallback


def _cci_years(methodology: MethodologyParams) -> list[int]:
    """Годы CCI: исторические средние и наблюдаемый ряд 2019–2024."""
    years = {
        int(methodology.history_start_year),
        int(methodology.history_end_year),
    }
    years.update(range(CCI_FIRST_YEAR, CCI_LAST_YEAR + 1))
    return sorted(years)


def _cci_sources(
    paths: Sequence[Path], tile_key: str, when: date
) -> list[SourceInfo]:
    """Провенанс CCI по фактически материализованным файлам."""
    entries: list[SourceInfo] = []
    for path in paths:
        year = int(Path(path).stem.rsplit("_", 1)[-1])
        digest = sha256_file(path)
        for role in ("AGB", "AGB_SD"):
            href = download.build_hrefs(
                download.CCI_SOURCE_ID, role, tile_key, years=[year]
            )[0]
            entries.append(
                SourceInfo(
                    name=(
                        f"{clip.CCI_PRODUCT} {role} {year} "
                        f"[{tile_key}] (скачано)"
                    ),
                    version=CCI_VERSION,
                    sha256=digest,
                    date=when,
                    uri=href,
                )
            )
    return entries


def _gfc_sources(path: Path, tile_key: str, when: date) -> list[SourceInfo]:
    """Провенанс GFC по фактически материализованному файлу."""
    digest = sha256_file(path)
    return [
        SourceInfo(
            name=f"{clip.GFC_PRODUCT} {role} [{tile_key}] (скачано)",
            version=GFC_VERSION,
            sha256=digest,
            date=when,
            uri=download.build_hrefs(
                download.GFC_SOURCE_ID, role, tile_key
            )[0],
        )
        for role in clip.GFC_BAND_ORDER
    ]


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
        try:
            with rasterio.open(path) as src:
                uri = src.tags().get("source_url")
        except rasterio.errors.RasterioIOError:
            uri = None
        entries.append(
            SourceInfo(
                name=f"{clip.MODIS_PRODUCT} {role} [{tile_key}] (скачано)",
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


def prepare_remote_part(
    geometry: BaseGeometry,
    request: CalculateRequest,
    params: Params | MethodologyParams,
    *,
    session: Session | None = None,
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

    # Защита от тяжёлого синхронного запроса: слишком большая часть остатка.
    max_area_ha = settings.remote_max_area_ha()
    if requested_area > max_area_ha:
        raise RemotePartError(
            "площадь остатка вне AOI "
            f"{requested_area:.2f} га превышает лимит "
            f"REMOTE_MAX_AREA_HA={max_area_ha:g} га"
        )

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
    cci_tile = _tile_key(download.CCI_SOURCE_ID, effective, DEFAULT_CCI_TILE)
    try:
        cci_paths = clip.materialize_cci(
            data_dir,
            key,
            effective,
            _cci_years(methodology),
            session=session,
            tile_key=cci_tile,
        )
    except Exception as exc:
        raise RemotePartError(
            _safe(f"не удалось скачать CCI: {exc}")
        ) from exc
    # Провенанс — best-effort: сбой хэширования не должен рушить готовую часть.
    try:
        sources.extend(_cci_sources(cci_paths, cci_tile, when))
    except Exception as exc:
        warnings.append(_safe(f"провенанс CCI недоступен: {exc}"))

    # GFC — вспомогательный слой изменений: его сбой не рушит расчёт.
    gfc_tile = _tile_key(download.GFC_SOURCE_ID, effective, DEFAULT_GFC_TILE)
    try:
        gfc_path = clip.materialize_gfc(
            data_dir, key, effective, session=session, tile_key=gfc_tile
        )
    except Exception as exc:
        warnings.append(_safe(f"слой GFC недоступен: {exc}"))
    else:
        try:
            sources.extend(_gfc_sources(gfc_path, gfc_tile, when))
        except Exception as exc:
            warnings.append(_safe(f"провенанс GFC недоступен: {exc}"))

    # MODIS — тоже вспомогательный и с ограниченным окном годов.
    if MODIS_YEARS:
        modis_tile = _tile_key(
            download.MODIS_SOURCE_ID, effective, DEFAULT_MODIS_TILE
        )
        try:
            modis_paths = clip.materialize_modis(
                data_dir,
                key,
                effective,
                min(MODIS_YEARS),
                max(MODIS_YEARS),
                session=session,
                tile_key=modis_tile,
            )
        except Exception as exc:
            warnings.append(_safe(f"слой MODIS недоступен: {exc}"))
        else:
            try:
                sources.extend(_modis_sources(modis_paths, modis_tile, when))
            except Exception as exc:
                warnings.append(_safe(f"провенанс MODIS недоступен: {exc}"))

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
        sources=_dedupe_sources(sources),
        warnings=_dedupe(warnings),
    )


__all__ = [
    "MIN_REMOTE_AREA_HA",
    "RemotePart",
    "RemotePartError",
    "RemotePartUncovered",
    "prepare_remote_part",
]

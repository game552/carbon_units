"""Сквозной оркестратор расчёта потенциальных углеродных единиц (срез S10).

Модуль связывает готовые «кирпичи» проекта в один отчёт контракта
:mod:`app.api.schemas.report`:

* геометрия запроса разбивается по AOI (:func:`app.core.geometry.split_by_aoi`);
* базовая линия ``E_base`` берётся из ``baseline.csv``;
* наблюдаемые выбросы ``E_proj`` — из ESA CCI Biomass 2019–2024;
* запас, годовой ряд и неопределённость — из ``app.core.stock`` и
  ``app.core.report``;
* единицы ``Q`` — по формулам ``calc_units``.

Расчётная функция :func:`calculate` — чистая: она не открывает БД и не знает
про ``DATABASE_URL``. Сохранение вынесено в отдельную обёртку
:func:`calculate_and_save`, которой сессию передаёт вызывающий код (API,
тесты). Ошибки данных не выходят наружу трейсбеком: отчёт получает статус
``failed``/``partial`` и понятную причину на русском.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence
from uuid import UUID, uuid4

import rasterio
from shapely.geometry.base import BaseGeometry
from sqlalchemy.orm import Session

from app.api.schemas.report import (
    SCHEMA_VERSION,
    ChangesFeatureCollection,
    ChangeFeature,
    ChangeProperties,
    DatesInfo,
    InputInfo,
    MethodologyInfo,
    ParamsInfo,
    Report,
    ReportStatus,
    SourceInfo,
    StockInfo,
    UncertaintyInfo,
    UnitsInfo,
    YearlyPoint,
    YearlySeries,
)
from app.api.schemas.request import CalculateRequest
from app.core import settings
from app.core.baseline import (
    BaselineError,
    BaselineTable,
    load_baseline_table,
)
from app.core.catalog import catalog_index, load_catalog, sha256_file
from app.core.changes import changes_features
from app.core.geometry import (
    leftover_geometries,
    load_polygon,
    polygon_area_ha,
    split_by_aoi,
)
from app.core.methodology import area_warnings, methodology_info
from app.core.params import load_params
from app.core.redact import dedupe as _dedupe
from app.core.redact import short_reason as _short_reason
from app.core.reference import (
    AREAS_FILENAME,
    BASELINE_RELPATH,
    CATALOG_FILENAME,
    DB_SOURCE_NAME,
    PARAMS_RELPATH,
    ReferenceData,
    ReferenceDataUnavailable,
)
from app.core.report import (
    build_stock_info,
    build_units_metrics,
    build_yearly_series,
    dedupe_sources,
)
from app.core.tiles import split_antimeridian
from app.core.stock import (
    DEFAULT_DATA_DIR,
    DEFAULT_FIRST_YEAR,
    DEFAULT_LAST_YEAR,
    StockError,
    YearlyStock,
    stock_series,
)
from app.core.uncertainty import uncertainty_range
from app.db import repository
from app.service import remote_part
from scripts.carbon_units import (
    Params,
    Part,
    Result,
    baseline_emissions,
    calc_units,
)

# Данные CCI покрывают 2019–2024: последний год — «отчётный».
CCI_FIRST_YEAR = DEFAULT_FIRST_YEAR
CCI_LAST_YEAR = DEFAULT_LAST_YEAR

# Годы потерь для GeoJSON-фич изменений (как в S8 по умолчанию).
CHANGES_YEARS = (2020, 2024)

# Подстановка в ``input.aoi_ids``, когда пересечений с AOI нет.
NO_AOI_ID = "вне_AOI"

# Причина сценарного продолжения за пределами наблюдений CCI.
# Допущение по SD: вклад экстраполируемой части растёт линейно с числом лет
# периода прогноза (см. ``_build_uncertainty``), поэтому на 2019–2029
# диапазон [L, U] не уже, чем на 2019–2024.
FORECAST_REASON = (
    "прогноз за пределами наблюдений CCI (2024): тренд 2019–2024 "
    "экстраполирован на запрошенный период, значения сценарные; "
    "SD прогноза растёт линейно с числом лет прогноза (сценарное допущение)"
)

# Горизонт наблюдений CCI, в годах: используется для масштаба SD прогноза.
OBSERVED_HORIZON_YEARS = CCI_LAST_YEAR - CCI_FIRST_YEAR

# Единица выбросов в отчёте.
EMISSIONS_UNIT = "т CO2-экв."

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------
# Промежуточные структуры
# --------------------------------------------------------------------------


@dataclass
class _PartData:
    """Данные одной части запроса (пересечение с AOI)."""

    aoi_id: str
    geometry: BaseGeometry
    area_ha: float
    # Каталог растров части: известные AOI читают общий ``data_dir``,
    # синтетический остаток — свой каталог материализованных окон.
    data_dir: Path | None = None
    series: dict[int, YearlyStock] = field(default_factory=dict)
    e_base: float | None = None
    e_proj: float | None = None
    growth: float | None = None
    errors: list[str] = field(default_factory=list)

    @property
    def has_observations(self) -> bool:
        """Есть ли у части полный наблюдаемый ряд CCI 2019–2024."""
        return all(year in self.series for year in range(CCI_FIRST_YEAR, CCI_LAST_YEAR + 1))

    def total_tc(self, year: int) -> float | None:
        """Суммарная масса углерода части за год (наблюдение или сценарий)."""
        if year in self.series:
            return self.series[year].total_tc
        if not self.has_observations or self.growth is None:
            return None
        base = self.series[CCI_LAST_YEAR].total_tc
        return base + self.area_ha * self.growth * (year - CCI_LAST_YEAR)


# --------------------------------------------------------------------------
# Загрузка входных данных
# --------------------------------------------------------------------------


def _resolve_data_dir(data_dir: str | Path | None) -> Path:
    """Каталог данных: переданный или ``app/data`` по умолчанию."""
    return Path(data_dir) if data_dir is not None else Path(DEFAULT_DATA_DIR)


def _resolve_path(
    explicit: str | Path | None, base: Path, relative: str
) -> Path:
    """Путь из аргумента или относительный путь внутри каталога данных."""
    return Path(explicit) if explicit is not None else base / relative


def _load_aoi_geometries(
    data_dir: Path, areas_path: str | Path | None
) -> dict[str, BaseGeometry]:
    """Полигоны всех AOI из ``areas.geojson``: ``{aoi_id: geometry}``."""
    path = _resolve_path(areas_path, data_dir, AREAS_FILENAME)
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if payload.get("type") == "FeatureCollection":
        features = list(payload.get("features") or [])
    elif payload.get("type") == "Feature":
        features = [payload]
    else:
        # «Голая» геометрия без Feature не содержит ``aoi_id``: раньше такой
        # элемент молча отбрасывался, и любой файл сводился к ValueError ниже.
        raise ValueError(
            f"{path}: ожидается FeatureCollection или Feature с aoi_id, "
            f"получено {payload.get('type')!r}"
        )

    result: dict[str, BaseGeometry] = {}
    for feature in features:
        properties = feature.get("properties") or {}
        aoi_id = properties.get("aoi_id") or feature.get("id")
        if not aoi_id:
            continue
        result[str(aoi_id)] = load_polygon(feature)

    if not result:
        raise ValueError(f"в {path} нет ни одного AOI с полигоном")
    return result


def _load_methodology(methodology: Any) -> Params:
    """``Params`` из уже разобранных параметров методики (или значения в коде)."""
    if methodology is None:
        return Params()
    return Params(
        c_to_co2=methodology.c_to_co2,
        unc_threshold=methodology.unc_threshold,
        buffer_share=methodology.buffer_share,
        cf_agb=methodology.cf_agb,
        unc_stop_ratio=methodology.unc_stop_ratio,
        lk=methodology.lk,
    )


def _params_info(methodology: Any, params: Params) -> ParamsInfo:
    """``ParamsInfo`` из разобранных параметров методики (или ``Params``)."""
    return ParamsInfo(
        c_to_co2=getattr(methodology, "c_to_co2", params.c_to_co2),
        unc_threshold=getattr(methodology, "unc_threshold", params.unc_threshold),
        buffer_share=getattr(methodology, "buffer_share", params.buffer_share),
        # Доля к выпуску — производная величина методики (1 − BUF),
        # берём её из ``Params``, а не пересчитываем вручную.
        issue_share=params.issue_share,
        cf_agb=getattr(methodology, "cf_agb", params.cf_agb),
        unc_stop_ratio=getattr(
            methodology, "unc_stop_ratio", params.unc_stop_ratio
        ),
        lk=getattr(methodology, "lk", params.lk),
        # Цены проходят ту же проверку, что и при расчёте стоимости:
        # отрицательная/NaN цена в CSV не должна ронять отчёт 500-й ошибкой.
        price_low=_price_or_none(getattr(methodology, "price_low", None)),
        price_base=_price_or_none(getattr(methodology, "price_base", None)),
        price_high=_price_or_none(getattr(methodology, "price_high", None)),
    )


def _dates_info(
    methodology: Any, computed_at: datetime, scenario_end_year: int
) -> DatesInfo:
    """Ключевые годы методики и год конца сценария из запроса."""
    return DatesInfo(
        computed_at=computed_at,
        history_start_year=int(getattr(methodology, "history_start_year", 2015)),
        history_end_year=int(getattr(methodology, "history_end_year", 2019)),
        scenario_end_year=int(scenario_end_year),
    )


# --------------------------------------------------------------------------
# Провенанс источников
# --------------------------------------------------------------------------


def _parse_date(value: Any, fallback: date) -> date:
    """Дата из ячейки каталога; при ошибке — запасное значение."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return fallback


def _build_sources(
    aoi_ids: Sequence[str],
    *,
    reference: ReferenceData,
    catalog_path: str | Path | None,
    data_dir: Path,
    computed_at: datetime,
) -> list[SourceInfo]:
    """Источники расчёта: SHA-256 и версии из каталога файлов.

    CSV-режим сохраняет прежний провенанс: для каждого AOI берутся граничные
    годы CCI (2019 и 2024) плюс строки ``baseline.csv`` и ``parameters.csv``
    (запись каталога или SHA-256 самого файла). В режиме БД к источникам CCI
    из каталога БД добавляется запись «Справочники БД» с отпечатком
    :meth:`ReferenceData.fingerprint` — правка справочника меняет провенанс,
    а значит и ``input_hash`` расчёта.
    """
    if reference.is_db:
        catalog = catalog_index(reference.catalog)
    else:
        try:
            catalog = catalog_index(
                load_catalog(
                    catalog_path
                    if catalog_path is not None
                    else data_dir / CATALOG_FILENAME
                )
            )
        except (OSError, ValueError):
            catalog = {}

    fallback_date = computed_at.date()
    entries: list[SourceInfo] = []
    seen: set[tuple[str, str, str, date]] = set()

    def add(
        name: str,
        version: Any,
        sha256: Any,
        when: Any,
        uri: Any = None,
    ) -> bool:
        digest = str(sha256 or "").lower()
        if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            return False
        entry_date = _parse_date(when, fallback_date)
        key = (name, str(version or ""), digest, entry_date)
        if key in seen:
            return False
        seen.add(key)
        entries.append(
            SourceInfo(
                name=name,
                version=str(version) if version not in (None, "") else "не указана",
                sha256=digest,
                date=entry_date,
                uri=str(uri) if uri else None,
            )
        )
        return True

    for aoi_id in sorted(set(aoi_ids)):
        for year in (CCI_FIRST_YEAR, CCI_LAST_YEAR):
            relative = f"{aoi_id}/CCI_Biomass_{year}.tif"
            row = catalog.get(relative)
            if row is None:
                continue
            add(
                f"ESA CCI Biomass {aoi_id} ({year})",
                row.get("product_version"),
                row.get("sha256"),
                row.get("retrieved_or_created_date"),
            )

    if reference.is_db:
        # Один отпечаток на весь набор справочников: версия «db», URI-метка
        # источника. Хеш — 64 hex, поэтому контракт SourceInfo соблюдён.
        add(DB_SOURCE_NAME, "db", reference.fingerprint(), fallback_date, "db:reference")
    else:
        # Файлы методики обязательны в провенансе, независимо от AOI-строк.
        for relative, path, name in (
            (
                BASELINE_RELPATH,
                reference.baseline_path or data_dir / BASELINE_RELPATH,
                "Базовая линия методики (baseline.csv)",
            ),
            (
                PARAMS_RELPATH,
                reference.params_path or data_dir / PARAMS_RELPATH,
                "Параметры методики (parameters.csv)",
            ),
        ):
            row = catalog.get(relative)
            if row is not None and add(
                name,
                row.get("product_version"),
                row.get("sha256"),
                row.get("retrieved_or_created_date"),
            ):
                continue
            try:
                digest = sha256_file(path)
            except OSError:
                # Файл недоступен — пометить его в провенансе нечем.
                continue
            add(name, "1.0", digest, fallback_date)

    if not entries:
        # Контракт требует хотя бы один источник: оставляем явную пометку.
        entries.append(
            SourceInfo(
                name="Данные расчёта недоступны",
                version="н/д",
                sha256="0" * 64,
                date=fallback_date,
            )
        )
    return entries


# --------------------------------------------------------------------------
# Кэш тяжёлых растровых операций
# --------------------------------------------------------------------------


def _geometry_from_wkb(geometry_wkb_hex: str) -> BaseGeometry:
    """Shapely-геометрия из hex-WKB (ключ кэша не зависит от объекта)."""
    from shapely import wkb

    return wkb.loads(bytes.fromhex(geometry_wkb_hex))


def _geometry_digest(geometry_wkb_hex: str) -> str:
    """SHA-256 WKB-геометрии: в ключе кэша хранится хеш, а не мегабайты WKB."""
    return hashlib.sha256(geometry_wkb_hex.encode("ascii")).hexdigest()


# Кэши ограничены числом записей; ключи — по хешу WKB, чтобы большие
# пользовательские полигоны не удерживались в памяти ключами.
_CACHE_LOCK = threading.Lock()
_CHANGES_CACHE: OrderedDict[tuple, tuple] = OrderedDict()
_CHANGES_CACHE_MAX = 16
_STOCK_CACHE: OrderedDict[tuple, tuple] = OrderedDict()
_STOCK_CACHE_MAX = 64
_UNCERTAINTY_CACHE: OrderedDict[tuple, dict[str, Any]] = OrderedDict()
_UNCERTAINTY_CACHE_MAX = 64


def _cache_get(cache: OrderedDict, key: tuple) -> Any:
    with _CACHE_LOCK:
        value = cache.get(key)
        if value is not None:
            cache.move_to_end(key)
        return value


def _cache_put(cache: OrderedDict, maxsize: int, key: tuple, value: Any) -> None:
    with _CACHE_LOCK:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > maxsize:
            cache.popitem(last=False)


def _cache_clear(cache: OrderedDict) -> None:
    with _CACHE_LOCK:
        cache.clear()


def _cached_changes(
    aoi_id: str, geometry_wkb_hex: str, data_dir_key: str, cf: float
) -> tuple[dict[str, Any], ...]:
    """Изменения покрова AOI по пересечению с запросом (кэш на процесс).

    ``cf`` входит в ключ, потому что от него зависит оценка ΔC по событиям:
    смена параметра методики не должна отдавать результат старого расчёта.
    ``data_dir_key`` разводит каталоги данных. Исключения не кэшируются:
    в кэш попадает только успешный результат, поэтому временный сбой чтения
    не «залипает» навсегда.
    """
    key = (
        aoi_id,
        _geometry_digest(geometry_wkb_hex),
        data_dir_key,
        float(cf),
    )
    cached = _cache_get(_CHANGES_CACHE, key)
    if cached is not None:
        return cached
    geometry = _geometry_from_wkb(geometry_wkb_hex)
    result = tuple(
        changes_features(
            aoi_id,
            geometry,
            years=CHANGES_YEARS,
            data_dir=data_dir_key,
            cf_agb=cf,
            include_geometry=True,
        )
    )
    _cache_put(_CHANGES_CACHE, _CHANGES_CACHE_MAX, key, result)
    return result


_cached_changes.cache_clear = lambda: _cache_clear(_CHANGES_CACHE)  # type: ignore[attr-defined]


def _cached_stock_series(
    aoi_id: str,
    year_start: int,
    year_end: int,
    geometry_wkb_hex: str,
    data_dir_key: str,
    cf: float,
) -> tuple[YearlyStock, ...]:
    """Наблюдаемый ряд CCI ``year_start..year_end`` (кэш по AOI/геометрии/CF)."""
    key = (
        aoi_id,
        year_start,
        year_end,
        _geometry_digest(geometry_wkb_hex),
        data_dir_key,
        float(cf),
    )
    cached = _cache_get(_STOCK_CACHE, key)
    if cached is not None:
        return cached
    geometry = _geometry_from_wkb(geometry_wkb_hex)
    result = tuple(
        stock_series(
            aoi_id,
            range(year_start, year_end + 1),
            polygon=geometry,
            data_dir=data_dir_key,
            cf=cf,
        )
    )
    _cache_put(_STOCK_CACHE, _STOCK_CACHE_MAX, key, result)
    return result


_cached_stock_series.cache_clear = lambda: _cache_clear(_STOCK_CACHE)  # type: ignore[attr-defined]


def _uncertainty_range_cached(
    aoi_id: str,
    year_start: int,
    year_end: int,
    geometry_wkb_hex: str,
    data_dir_key: str,
    cf: float,
    c_to_co2: float,
) -> dict[str, Any]:
    """Сценарный диапазон E по двум годам CCI (кэш по тем же ключам, что и ряд)."""
    key = (
        aoi_id,
        year_start,
        year_end,
        _geometry_digest(geometry_wkb_hex),
        data_dir_key,
        float(cf),
        float(c_to_co2),
    )
    cached = _cache_get(_UNCERTAINTY_CACHE, key)
    if cached is not None:
        return cached
    geometry = _geometry_from_wkb(geometry_wkb_hex)
    result = uncertainty_range(
        aoi_id,
        year_start,
        year_end,
        polygon=geometry,
        data_dir=data_dir_key,
        cf=cf,
        c_to_co2=c_to_co2,
    )
    _cache_put(_UNCERTAINTY_CACHE, _UNCERTAINTY_CACHE_MAX, key, result)
    return result


_uncertainty_range_cached.cache_clear = lambda: _cache_clear(_UNCERTAINTY_CACHE)  # type: ignore[attr-defined]


def _cached_uncertainty_range(
    aoi_id: str,
    year_start: int,
    year_end: int,
    geometry_wkb_hex: str,
    data_dir_key: str,
    cf: float,
    c_to_co2: float,
) -> dict[str, Any]:
    """Копия диапазона из кэша: наружу не уходит общий мутабельный dict."""
    return dict(
        _uncertainty_range_cached(
            aoi_id,
            year_start,
            year_end,
            geometry_wkb_hex,
            data_dir_key,
            cf,
            c_to_co2,
        )
    )


# Кэш сбрасывается по имени обёртки: тестам и диагностике нужен ``cache_clear``.
_cached_uncertainty_range.cache_clear = _uncertainty_range_cached.cache_clear  # type: ignore[attr-defined]


def _change_features(
    parts: Sequence[_PartData], data_dir: Path, cf: float
) -> tuple[ChangesFeatureCollection, list[str]]:
    """GeoJSON изменений: свойства S8 и геометрия затронутых пикселей.

    ``changes_features`` возвращает GeoJSON Feature: ``properties`` (площадь
    события, даты, ΔC) и ``geometry`` — полигон затронутых пикселей в
    EPSG:4326 (или ``None``, если построить достоверную геометрию нельзя,
    причина тогда в ``evidence``). Геометрию части запроса сюда не
    подставляем: площадь события и его контур должны соответствовать друг
    другу.

    Ошибки анализа изменений не глотаются: они пишутся в лог и возвращаются
    как причины для ``status_reason``. Сам расчёт единиц от вспомогательного
    слоя не зависит — статус и ``Q`` здесь не меняются.
    """
    features: list[ChangeFeature] = []
    reasons: list[str] = []
    skipped_properties = 0
    for part in parts:
        if part.geometry.geom_type not in ("Polygon", "MultiPolygon"):
            continue
        try:
            raw = _cached_changes(
                part.aoi_id,
                part.geometry.wkb_hex,
                str(part.data_dir or data_dir),
                float(cf),
            )
        except Exception as exc:  # изменения вспомогательные: расчёт не рушим
            logger.warning(
                "анализ изменений недоступен для AOI %s: %s", part.aoi_id, exc
            )
            reasons.append(f"анализ изменений недоступен: {exc}")
            continue
        for feature in raw:
            # Причина из источника может содержать абсолютные пути — в отчёт
            # она попадает уже в коротком виде, полный текст остаётся в логе.
            properties = dict(feature.get("properties") or {})
            evidence = properties.get("evidence")
            if isinstance(evidence, list):
                properties["evidence"] = [
                    _short_reason(str(item)) for item in evidence
                ]
            try:
                # Геометрия валидируется вместе со свойствами: некорректная
                # геометрия одной фичи не должна ронять весь расчёт.
                model = ChangeProperties.model_validate(properties)
                built = ChangeFeature(
                    geometry=feature.get("geometry"),
                    properties=model,
                )
            except Exception as exc:
                logger.warning(
                    "свойства или геометрия изменения AOI %s не прошли "
                    "валидацию: %s",
                    part.aoi_id,
                    exc,
                )
                skipped_properties += 1
                continue
            features.append(built)
    if skipped_properties:
        reasons.append(
            "анализ изменений: пропущено событий с некорректными свойствами "
            f"или геометрией: {skipped_properties}"
        )
    return ChangesFeatureCollection(features=features), reasons


# --------------------------------------------------------------------------
# Расчёт по частям
# --------------------------------------------------------------------------


def _observed_series(
    aoi_id: str, geometry: BaseGeometry, data_dir: Path, cf: float
) -> dict[int, YearlyStock]:
    """Наблюдаемый ряд CCI 2019–2024 по пересечению с запросом."""
    rows = _cached_stock_series(
        aoi_id,
        CCI_FIRST_YEAR,
        CCI_LAST_YEAR,
        geometry.wkb_hex,
        str(data_dir),
        float(cf),
    )
    return {row.year: row for row in rows}


def _projected_emissions(
    part: _PartData, year_start: int, year_end: int, params: Params
) -> float | None:
    """``E_proj`` части: наблюдения внутри 2019–2024 или их тренд вне окна."""
    if not part.has_observations:
        return None
    if year_start < CCI_FIRST_YEAR:
        return None

    if year_end <= CCI_LAST_YEAR:
        if year_start not in part.series or year_end not in part.series:
            return None
        delta = part.series[year_end].total_tc - part.series[year_start].total_tc
        return -delta * params.c_to_co2

    start_total = part.total_tc(year_start)
    end_total = part.total_tc(year_end)
    if start_total is None or end_total is None:
        return None
    return -(end_total - start_total) * params.c_to_co2


def _baseline_period_reason(
    table: Any,
    aoi_id: str,
    year_start: int,
    year_end: int,
    fallback: str,
) -> str:
    """Понятная причина, если период запроса вне покрытия baseline-таблицы.

    Таблица может быть непустой, но не содержать запрошенные годы (например,
    горизонт методики закончился раньше). Тогда общее «базовая линия
    недоступна» скрывает реальную причину — показываем покрытие таблицы.
    """
    try:
        lo, hi = table.coverage(aoi_id, "AGB")
    except (AttributeError, BaselineError, KeyError, TypeError, ValueError):
        return fallback
    if year_start < lo or year_end > hi:
        return (
            f"период {year_start}–{year_end} вне покрытия базовой линии "
            f"методики ({lo}–{hi}); единицы не рассчитываются"
        )
    return fallback


def _collect_part(
    aoi_id: str,
    geometry: BaseGeometry,
    area_ha: float,
    request: CalculateRequest,
    table: Any,
    params: Params,
    data_dir: Path,
) -> _PartData:
    """Собирает наблюдаемые данные и ``E_base``/``E_proj`` одной части."""
    part = _PartData(
        aoi_id=aoi_id, geometry=geometry, area_ha=area_ha, data_dir=data_dir
    )

    try:
        part.series = _observed_series(aoi_id, geometry, data_dir, params.cf_agb)
        first = part.series[CCI_FIRST_YEAR].carbon_tc_ha
        last = part.series[CCI_LAST_YEAR].carbon_tc_ha
        part.growth = (last - first) / (CCI_LAST_YEAR - CCI_FIRST_YEAR)
    except (StockError, OSError, rasterio.errors.RasterioError) as exc:
        # Полный текст (с путями) — в лог; в отчёт причина попадает сокращённой.
        logger.warning("%s: нет данных ESA CCI Biomass: %s", aoi_id, exc)
        part.errors.append(f"{aoi_id}: нет данных ESA CCI Biomass ({exc})")

    try:
        part.e_base = baseline_emissions(
            [Part(aoi_id, area_ha, request.year_start, request.year_end)],
            table,
            params,
        )
    except BaselineError as exc:
        reason = _baseline_period_reason(
            table, aoi_id, request.year_start, request.year_end, str(exc)
        )
        logger.warning("%s: базовая линия недоступна: %s", aoi_id, exc)
        part.errors.append(f"{aoi_id}: {reason}")

    if part.has_observations:
        part.e_proj = _projected_emissions(
            part, request.year_start, request.year_end, params
        )
        if part.e_proj is None:
            part.errors.append(
                f"{aoi_id}: период {request.year_start}–{request.year_end} "
                "не покрыт наблюдениями CCI 2019–2024"
            )
    return part


# --------------------------------------------------------------------------
# Сборка блоков отчёта
# --------------------------------------------------------------------------


def _stocks_mapping(
    parts: Sequence[_PartData],
) -> dict[str, list[YearlyStock]] | None:
    """Словарь «AOI -> годовой ряд» для ``stock/report`` (или ``None``)."""
    if not parts or not all(part.has_observations for part in parts):
        return None
    return {
        part.aoi_id: [part.series[year] for year in sorted(part.series)]
        for part in parts
    }


def _suitable_area(parts: Sequence[_PartData], year: int) -> float | None:
    """Площадь с пригодными данными CCI за год (сумма по частям).

    Берётся ``YearlyStock.area_ha`` — площадь пикселей с данными внутри
    пересечения запроса и AOI. Если данных за год нет ни у одной части,
    возвращается ``None``: ноль был бы выдачей отсутствия за измерение.
    """
    areas = [
        part.series[year].area_ha for part in parts if year in part.series
    ]
    if not areas:
        return None
    return float(sum(areas))


def _build_stock(stocks: Mapping[str, Sequence[YearlyStock]] | None) -> StockInfo:
    """Текущий (2024) запас, взвешенный по площади, через ``stock/report``.

    Если наблюдаемого ряда нет, ``current_tc_ha=None``: ноль был бы
    фиктивной величиной, а не измерением.
    """
    if stocks is None:
        return StockInfo(current_tc_ha=None, year=CCI_LAST_YEAR, total_tc=None)
    try:
        return build_stock_info(stocks, year=CCI_LAST_YEAR)
    except StockError:
        return StockInfo(current_tc_ha=None, year=CCI_LAST_YEAR, total_tc=None)


def _total_tc(parts: Sequence[_PartData], year: int) -> float:
    """Суммарная масса углерода частей за год (наблюдение или сценарий)."""
    return sum(part.total_tc(year) or 0.0 for part in parts)


def _build_yearly(
    parts: Sequence[_PartData],
    stocks: Mapping[str, Sequence[YearlyStock]] | None,
    year_start: int,
    year_end: int,
    params: Params,
    *,
    extend: bool,
) -> YearlySeries:
    """Годовой ряд за запрошенный период (наблюдения и, при прогнозе, сценарий).

    Ряд обрезается по ``[year_start, year_end]``: отчёт за 2019–2020 не должен
    показывать накопленное за 2019–2024. Первая точка ряда имеет нулевые
    ``delta_tc_ha``/``emissions_t_co2e``; накопленные величины лежат отдельно.
    Без наблюдений ряд пуст — подставлять нулевые годы не нужно.
    """
    empty = YearlySeries(
        points=[],
        cumulative_delta_tc_ha=0.0,
        cumulative_emissions_t_co2e=0.0,
    )
    if stocks is None:
        return empty

    try:
        observed = build_yearly_series(stocks, c_to_co2=params.c_to_co2)
    except StockError:
        return empty

    points = list(observed.points)
    total_area = sum(part.area_ha for part in parts)

    if extend and year_end > CCI_LAST_YEAR:
        for year in range(CCI_LAST_YEAR + 1, year_end + 1):
            total = _total_tc(parts, year)
            raw_stock = total / total_area if total_area > 0 else 0.0
            points.append(
                YearlyPoint(
                    year=year,
                    stock_tc_ha=max(0.0, raw_stock),
                    delta_tc_ha=0.0,
                    emissions_t_co2e=0.0,
                )
            )

    first_year = max(int(year_start), CCI_FIRST_YEAR)
    points = [point for point in points if first_year <= point.year <= int(year_end)]
    if not points:
        return empty

    rebuilt: list[YearlyPoint] = []
    prev_stock: float | None = None
    prev_total = 0.0
    for point in points:
        total = _total_tc(parts, point.year)
        if prev_stock is None:
            delta_tc_ha = 0.0
            emissions = 0.0
        else:
            delta_tc_ha = point.stock_tc_ha - prev_stock
            emissions = -(total - prev_total) * params.c_to_co2
        rebuilt.append(
            YearlyPoint(
                year=point.year,
                stock_tc_ha=point.stock_tc_ha,
                delta_tc_ha=delta_tc_ha,
                emissions_t_co2e=emissions,
            )
        )
        prev_stock = point.stock_tc_ha
        prev_total = total

    first_total = _total_tc(parts, rebuilt[0].year)
    return YearlySeries(
        points=rebuilt,
        cumulative_delta_tc_ha=rebuilt[-1].stock_tc_ha - rebuilt[0].stock_tc_ha,
        cumulative_emissions_t_co2e=-(prev_total - first_total) * params.c_to_co2,
    )


def _build_uncertainty(
    parts: Sequence[_PartData],
    request: CalculateRequest,
    params: Params,
    e_proj_total: float | None,
    forecast: bool,
    data_dir: Path,
) -> UncertaintyInfo | None:
    """Сценарный диапазон ``[L, U]`` вокруг ``E_proj`` по всем частям.

    Внутри наблюдений SD(E) берётся за запрошенные годы; при прогнозе — за
    2019–2024 и масштабируется линейно по числу лет периода прогноза
    (``year_end − max(year_start, 2019)``), сценарное допущение, чтобы
    ``U − L`` на 2019–2029 было не меньше, чем на 2019–2024, а короткий
    прогноз после 2024 не завышал интервал.

    SD независимых частей суммируется в квадратуре: ``sqrt(Σ sdᵢ²)``, а не
    линейно. ``None`` означает, что неопределённость посчитать не удалось:
    единицы в этом случае не рассчитываются, а причина попадает в отчёт.
    """
    if not parts or e_proj_total is None:
        return None
    if not forecast and request.year_end <= request.year_start:
        return None

    year_start, year_end = (
        (CCI_FIRST_YEAR, CCI_LAST_YEAR)
        if forecast
        else (request.year_start, request.year_end)
    )

    sds: list[float] = []
    k = 2.0
    for part in parts:
        if not part.has_observations:
            return None
        try:
            data = _cached_uncertainty_range(
                part.aoi_id,
                year_start,
                year_end,
                part.geometry.wkb_hex,
                str(part.data_dir or data_dir),
                float(params.cf_agb),
                float(params.c_to_co2),
            )
        except (ValueError, OSError, rasterio.errors.RasterioError):
            return None
        sds.append(float(data["sd_e"]))
        k = float(data["k"])

    sd_total = math.sqrt(sum(sd * sd for sd in sds))
    if forecast:
        # Линейный рост SD по фактическому периоду прогноза: отсчёт идёт от
        # ``max(year_start, 2019)``, а не от 2019 всегда — иначе запрос
        # 2025–2029 получал бы 10/5 = 2× вместо 4/5 = 0.8× (сценарное допущение).
        horizon = max(
            1, request.year_end - max(request.year_start, CCI_FIRST_YEAR)
        )
        scale = horizon / max(1, OBSERVED_HORIZON_YEARS)
        sd_total *= scale

    return UncertaintyInfo(
        lower=e_proj_total - k * sd_total,
        upper=e_proj_total + k * sd_total,
        label="сценарный",
        is_scenario=True,
        unit=EMISSIONS_UNIT,
    )


def _methodology_info(methodology: Any = None) -> MethodologyInfo:
    """Тексты методики под контракт 1.2 с фактическими CF и годами.

    ``parameters.csv`` может задавать другой CF_AGB, LK или годы горизонта,
    чем значения по умолчанию; тексты берут фактические значения.
    """
    return MethodologyInfo(
        **methodology_info(
            cf_agb=getattr(methodology, "cf_agb", None),
            lk=getattr(methodology, "lk", None),
            history_start_year=getattr(methodology, "history_start_year", None),
            history_end_year=getattr(methodology, "history_end_year", None),
            scenario_end_year=getattr(methodology, "scenario_end_year", None),
        )
    )


def _price_or_none(value: Any) -> float | None:
    """Цена из параметров методики; нечисловая или отрицательная — ``None``."""
    if value is None:
        return None
    try:
        price = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(price) or price < 0:
        return None
    return price


# --------------------------------------------------------------------------
# Синтетические части вне AOI (сетевой конвейер E2b-2)
# --------------------------------------------------------------------------


def _merge_baseline_tables(
    primary: BaselineTable | None,
    extras: Sequence[BaselineTable | None],
) -> BaselineTable | None:
    """Копия таблицы primary плюс строки синтетических частей.

    Общая таблица ``ReferenceData`` не мутируется: строки переносятся в
    новую ``BaselineTable`` (объекты ``Row`` не изменяются).
    """
    if primary is None:
        return None
    merged = BaselineTable(primary.hist_start, primary.hist_end)
    for aoi_id, pool in primary.keys():
        for row in primary.rows(aoi_id, pool):
            merged.add(aoi_id, pool, row)
    for extra in extras:
        if extra is None:
            continue
        for aoi_id, pool in extra.keys():
            for row in extra.rows(aoi_id, pool):
                merged.add(aoi_id, pool, row)
    return merged


def _restore_session(session: Session | None) -> None:
    """Восстанавливает сессию после ошибки конвейера (снимает PendingRollback).

    Если материализация/провенанс «оставили» сессию в неактивном состоянии,
    ``save_calc`` упадёт. Откат здесь возвращает сессию в рабочее состояние;
    расчёт и сохранение отчёта продолжаются, провенанс фрагмента теряется.
    """
    if session is None or session.is_active:
        return
    try:
        session.rollback()
    except Exception as exc:  # откат не должен маскировать исходную ошибку
        logger.warning("не удалось откатить сессию после ошибки конвейера: %s", exc)


def _prepare_remote_parts(
    query: BaseGeometry,
    aoi_geometries: Mapping[str, BaseGeometry],
    request: CalculateRequest,
    params: Any,
    *,
    session: Session | None,
    max_area_ha: float | None = None,
    max_parts: int | None = None,
    max_tiles: int | None = None,
    leftovers: Sequence[BaseGeometry] | None = None,
) -> tuple[list[remote_part.RemotePart], list[str], list[str]]:
    """Готовит синтетические части «остатка» запроса вне AOI.

    Возвращает ``(части, предупреждения, причины)``. Ошибка конвейера не
    поднимается наружу: она становится предупреждением и причиной, а расчёт
    продолжается по локально доступным AOI (fallback).
    """
    parts: list[remote_part.RemotePart] = []
    warnings: list[str] = []
    reasons: list[str] = []
    seen_keys: set[str] = set()

    if leftovers is None:
        try:
            # Порог читается из remote_part в момент вызова: подмена значения в
            # тестах/диагностике не требует перезагрузки модуля сервиса.
            leftovers = leftover_geometries(
                query, aoi_geometries, min_area_ha=remote_part.MIN_REMOTE_AREA_HA
            )
        except Exception as exc:  # разность геометрий не должна давать 500
            logger.warning("не удалось выделить остаток вне AOI: %s", exc)
            reason = f"не удалось выделить территорию вне AOI: {_short_reason(str(exc))}"
            return [], [reason], [reason]
    else:
        leftovers = list(leftovers)

    # Часть за дата-линией считаем отдельно: bbox 340° не должен попадать
    # в мозаику (иначе merge аллоцирует полосу на весь мир). Лимит частей
    # проверяем уже после разбиения, иначе одна полоса через ±180 обходит его.
    pieces = [
        piece for geometry in leftovers for piece in split_antimeridian(geometry)
    ]
    parts_limit = settings.remote_max_parts() if max_parts is None else int(max_parts)
    if len(pieces) > parts_limit:
        reason = (
            "остаток вне AOI разбит на "
            f"{len(pieces)} частей, превышен лимит "
            f"{parts_limit} (REMOTE_MAX_PARTS или async-лимит); "
            "расчёт разбит на части не выполняется"
        )
        logger.warning("%s", reason)
        return [], [reason], [reason]

    if pieces:
        # Очистка старого кэша — один раз на расчёт, а не на каждую часть.
        try:
            removed = remote_part._cleanup_stale_requests()
            if removed:
                logger.info("очищено устаревших каталогов запросов: %s", len(removed))
                try:
                    deleted = repository.delete_data_fragments(
                        [path.name for path in removed], session=session
                    )
                    if deleted:
                        logger.info(
                            "удалено устаревших записей провенанса: %s", deleted
                        )
                except Exception:
                    logger.warning(
                        "не удалось удалить провенанс удалённых каталогов запросов"
                    )
        except Exception:
            logger.warning("не удалось очистить устаревшие каталоги запросов")
    for piece in pieces:
        try:
            part = remote_part.prepare_remote_part(
                piece,
                request,
                params,
                session=session,
                max_area_ha=max_area_ha,
                max_tiles=max_tiles,
            )
        except remote_part.RemotePartUncovered as exc:
            # Остаток был, но покрытия источников для него нет: не теряем
            # его молча — стабильное предупреждение + причина статуса.
            _restore_session(session)
            logger.warning("%s", exc.reason)
            warnings.append(exc.reason)
            warnings.extend(_dedupe(exc.warnings))
            reasons.append(exc.reason)
            continue
        except remote_part.RemotePartError as exc:
            _restore_session(session)
            reason = f"расчёт по территории вне AOI недоступен: {exc.reason}"
            logger.warning("%s", reason)
            warnings.append(reason)
            reasons.append(reason)
            continue
        except Exception as exc:  # непредвиденный сбой конвейера — fallback
            # Конвейер мог уронить внешнюю сессию: без отката save_calc упадёт.
            _restore_session(session)
            logger.warning("сетевой конвейер вне AOI упал: %s", exc)
            reason = (
                "расчёт по территории вне AOI недоступен: "
                f"{_short_reason(str(exc))}"
            )
            warnings.append(reason)
            reasons.append(reason)
            continue
        if part is None or part.key in seen_keys:
            continue
        seen_keys.add(part.key)
        parts.append(part)
        warnings.extend(part.warnings)

    # Любая ошибка части могла оставить сессию неактивной: save_calc должен
    # получить рабочую сессию даже ценой потери провенанса фрагментов.
    _restore_session(session)
    return parts, _dedupe(warnings), _dedupe(reasons)


def _units_info(
    *,
    area_ha: float,
    dt: int,
    e_base: float | None,
    e_proj: float | None,
    params: Params,
    methodology: Any,
    uncertainty: UncertaintyInfo | None = None,
) -> tuple[UnitsInfo, Result]:
    """Единицы ``Q`` по ``calc_units`` и технические величины контракта 1.2.

    Все новые поля выводятся из уже посчитанных величин, формулы не меняются.
    ``R/H/H_R/UNC/V`` требуют диапазона ``[L, U]``: без него единицы нулевые.
    Метрики ``E_proj/A/dt`` считаются независимо и остаются заполненными.
    """
    metrics = build_units_metrics(e_proj, area_ha, dt, params)
    if e_base is None or e_proj is None or uncertainty is None:
        note = "нет обязательных данных для расчёта единиц"
        if e_base is not None and e_proj is not None and uncertainty is None:
            note = "недоступна сценарная неопределённость: единицы не рассчитываются"
        return UnitsInfo(potential_units=0, **metrics), Result(0, note=note)

    result = calc_units(
        area_ha,
        dt,
        e_base,
        e_proj,
        params.lk,
        uncertainty.lower,
        uncertainty.upper,
        params,
    )

    def cost(price: float | None) -> float | None:
        # При Q = 0 стоимость равна 0.0; без цены сценария — None.
        return None if price is None else float(result.Q) * price

    units = UnitsInfo(
        potential_units=int(result.Q),
        buffer_t_co2e=result.B if result.R_adj is not None else None,
        r_adj_t_co2e=result.R_adj,
        r_t_co2e=result.R,
        h_t_co2e=result.H,
        h_over_r=result.HR,
        unc_share=result.UNC,
        v_low_rub=cost(_price_or_none(getattr(methodology, "price_low", None))),
        v_base_rub=cost(_price_or_none(getattr(methodology, "price_base", None))),
        v_high_rub=cost(_price_or_none(getattr(methodology, "price_high", None))),
        **metrics,
    )
    return units, result


# --------------------------------------------------------------------------
# Отчёт об отказе
# --------------------------------------------------------------------------


def _failed_report(
    request: CalculateRequest,
    *,
    reason: str,
    area_ha: float,
    params: Params,
    methodology: Any,
    computed_at: datetime,
    sources: list[SourceInfo],
    extra_warnings: Sequence[str] | None = None,
) -> Report:
    """Валидный по контракту отчёт со статусом ``failed``.

    Где контракт допускает явное «данных нет», ставим его: ``stock.current_tc_ha``
    и ``yearly.points`` — пустые (``None``/``[]``), ``uncertainty.is_scenario``
    — ``False``. Площадь входа обязана быть ``> 0``, поэтому при неизвестной
    площади остаётся заглушка ``1.0`` (задокументирована в контракте).
    """
    aoi_ids = list(request.aoi_ids or [NO_AOI_ID])
    return Report(
        calc_id=uuid4(),
        status=ReportStatus.FAILED,
        # Пути из исключений остаются в логе, в отчёт идёт короткая причина.
        status_reason=_short_reason(reason),
        input=InputInfo(
            aoi_ids=aoi_ids,
            # area_ha по контракту > 0; 1.0 — явная заглушка «площадь неизвестна».
            area_ha=area_ha if area_ha > 0 else 1.0,
            year_start=request.year_start,
            year_end=request.year_end,
            geometry=request.geometry,
        ),
        stock=StockInfo(current_tc_ha=None, year=CCI_LAST_YEAR, total_tc=None),
        uncertainty=UncertaintyInfo(
            lower=0.0,
            upper=0.0,
            label="нет данных",
            is_scenario=False,
            unit=EMISSIONS_UNIT,
        ),
        units=UnitsInfo(potential_units=0),
        yearly=YearlySeries(
            points=[],
            cumulative_delta_tc_ha=0.0,
            cumulative_emissions_t_co2e=0.0,
        ),
        changes_geojson=ChangesFeatureCollection(),
        sources=sources,
        dates=_dates_info(methodology, computed_at, request.year_end),
        params=_params_info(methodology, params),
        schema_version=SCHEMA_VERSION,
        # Предупреждение по площади не зависит от статуса расчёта.
        warnings=_dedupe([*area_warnings(area_ha), *(extra_warnings or [])]),
        methodology=_methodology_info(methodology),
    )


# --------------------------------------------------------------------------
# Публичный расчёт
# --------------------------------------------------------------------------


def _reference_from_csv(
    base: Path,
    *,
    baseline_path: str | Path | None,
    params_path: str | Path | None,
    areas_path: str | Path | None,
    catalog_path: str | Path | None,
) -> ReferenceData:
    """Справочники из CSV/GeoJSON с сохранением точек подмены тестов.

    Загрузчики передаются явно из модуля сервиса: тесты подменяют
    ``calc_service.load_params`` и ждут, что расчёт использует подмену.
    """
    return ReferenceData.from_csv(
        data_dir=base,
        baseline_path=baseline_path,
        params_path=params_path,
        areas_path=areas_path,
        catalog_path=catalog_path,
        params_loader=load_params,
        baseline_loader=load_baseline_table,
        areas_loader=_load_aoi_geometries,
        catalog_loader=load_catalog,
    )


def calculate(
    request: CalculateRequest,
    *,
    reference: ReferenceData | None = None,
    data_dir: str | Path | None = None,
    baseline_path: str | Path | None = None,
    params_path: str | Path | None = None,
    areas_path: str | Path | None = None,
    catalog_path: str | Path | None = None,
    computed_at: datetime | None = None,
    calc_id: UUID | None = None,
    session: Session | None = None,
    max_area_ha: float | None = None,
    max_parts: int | None = None,
    max_tiles: int | None = None,
    query_geometry: BaseGeometry | None = None,
    precomputed_leftovers: Sequence[BaseGeometry] | None = None,
) -> Report:
    """Считает отчёт по валидированному запросу.

    Справочники приходят готовым :class:`ReferenceData`; без него они
    читаются из CSV/GeoJSON (прежнее поведение CLI и тестов).

    При ``aoi_ids`` в запросе расчёт идёт только по выбранным AOI и сеть не
    используется. Без ``aoi_ids`` «остаток» запроса вне AOI обслуживается
    сетевым конвейером (:mod:`app.service.remote_part`): CCI/GFC/MODIS
    материализуются в ``REQUESTS_DIR``, базовая линия строится «на лету».
    Необязательная ``session`` используется **только** для журнала
    фрагментов (``data_fragment``) внутри материализации; без неё расчёт
    остаётся полностью чистым и не открывает БД.

    Возвращает всегда валидный ``Report``: ошибки данных и падения сетевого
    конвейера отражаются в ``status``/``status_reason``/``warnings``, а не
    исключениями. Параметры ``*_path`` позволяют подменить файлы данных в
    тестах.
    """
    base = _resolve_data_dir(data_dir)
    when = computed_at or datetime.now(timezone.utc)

    if reference is None:
        reference = _reference_from_csv(
            base,
            baseline_path=baseline_path,
            params_path=params_path,
            areas_path=areas_path,
            catalog_path=catalog_path,
        )

    methodology = reference.params
    # Параметры читаются один раз за запрос; откат на дефолты помечается.
    params = _load_methodology(methodology)
    params_fallback = methodology is None
    if params_fallback:
        # Причина берётся из загрузчика (некорректный/отсутствующий файл),
        # чтобы отчёт не подменял ошибку данных общим «файл недоступен».
        detail = reference.params_error
        params_fallback_reason = (
            f"параметры методики недоступны: {detail}"
            if detail
            else "parameters.csv недоступен: используются значения параметров "
            "по умолчанию"
        )
    else:
        params_fallback_reason = None

    requested_aoi_ids = list(request.aoi_ids or [])
    requested_set = set(requested_aoi_ids)

    def sources_for(aoi_ids: Sequence[str]) -> list[SourceInfo]:
        """Провенанс в том же режиме, что и справочники."""
        return _build_sources(
            aoi_ids,
            reference=reference,
            catalog_path=catalog_path,
            data_dir=base,
            computed_at=when,
        )

    try:
        query = (
            query_geometry
            if query_geometry is not None
            else load_polygon(request.geometry.model_dump())
        )
        query_area = polygon_area_ha(query)
    except Exception as exc:  # некорректная геометрия не должна ломать API
        logger.warning("некорректная геометрия запроса: %s", exc)
        return _failed_report(
            request,
            reason=f"некорректная геометрия запроса: {exc}",
            area_ha=1.0,
            params=params,
            methodology=methodology,
            computed_at=when,
            sources=sources_for(requested_aoi_ids),
        )

    if reference.areas_error is not None:
        logger.warning("не удалось прочитать полигоны AOI: %s", reference.areas_error)
        return _failed_report(
            request,
            reason=f"не удалось прочитать полигоны AOI: {reference.areas_error}",
            area_ha=query_area,
            params=params,
            methodology=methodology,
            computed_at=when,
            sources=sources_for(requested_aoi_ids),
        )

    aoi_geometries = dict(reference.aoi_geometries)
    known_aoi_ids = set(aoi_geometries)
    if requested_set:
        aoi_geometries = {
            aoi_id: geometry
            for aoi_id, geometry in aoi_geometries.items()
            if aoi_id in requested_set
        }

    raw_parts = split_by_aoi(query, aoi_geometries)
    raw_parts.sort(key=lambda item: str(item["aoi_id"]))
    part_aoi_ids = {str(item["aoi_id"]) for item in raw_parts}

    # Запрошенные, но не посчитанные AOI не выпадают молча.
    # В режиме БД «areas.geojson» не упоминаем: справочник источник — БД.
    aoi_catalog = "справочнике (БД)" if reference.is_db else "areas.geojson"
    missing_reasons: list[str] = []
    for aoi_id in sorted(requested_set - known_aoi_ids):
        missing_reasons.append(f"AOI {aoi_id} отсутствует в {aoi_catalog}")
    for aoi_id in sorted((requested_set & known_aoi_ids) - part_aoi_ids):
        missing_reasons.append(
            f"полигон запроса не пересекается с AOI {aoi_id}"
        )

    sources = sources_for(
        [str(part["aoi_id"]) for part in raw_parts] or requested_aoi_ids
    )

    # Проверяем baseline ДО сетевого конвейера: без таблицы остаток всё равно
    # не посчитать, а материализация окон и запись ``data_fragment`` не нужны.
    if reference.baseline_table is None:
        reason = reference.baseline_error or "данные базовой линии недоступны"
        logger.warning("не удалось прочитать таблицу базовой линии: %s", reason)
        raw_area = sum(float(part["area_ha"]) for part in raw_parts)
        return _failed_report(
            request,
            reason=f"не удалось прочитать таблицу базовой линии: {reason}",
            area_ha=raw_area if raw_area > 0 else query_area,
            params=params,
            methodology=methodology,
            computed_at=when,
            sources=sources,
        )

    # Синтетический остаток запроса вне AOI: только если ``aoi_ids`` не задан.
    # Режим старых клиентов (``aoi_ids`` задан) не меняется — сеть не нужна.
    remote_parts: list[remote_part.RemotePart] = []
    remote_warnings: list[str] = []
    remote_reasons: list[str] = []
    if not requested_set:
        remote_parts, remote_warnings, remote_reasons = _prepare_remote_parts(
            query,
            aoi_geometries,
            request,
            methodology if methodology is not None else params,
            session=session,
            max_area_ha=max_area_ha,
            max_parts=max_parts,
            max_tiles=max_tiles,
            leftovers=precomputed_leftovers,
        )
        if remote_parts:
            sources = dedupe_sources(
                sources,
                [
                    source
                    for part in remote_parts
                    for source in part.sources
                ],
            )

    if not raw_parts and not remote_parts:
        if reference.is_db:
            no_intersection = (
                "полигон запроса не пересекается ни с одним AOI из "
                "справочника (БД); расчёт единиц невозможен"
            )
        else:
            no_intersection = (
                "полигон запроса не пересекается ни с одним AOI из "
                "areas.geojson; расчёт единиц невозможен"
            )
        if remote_reasons:
            # Остаток был, но сетевой конвейер недоступен/вне покрытия:
            # честный failed с причиной вместо прежнего «нет пересечения».
            reason = "; ".join([*remote_reasons, no_intersection, *missing_reasons])
        else:
            reason = "; ".join([no_intersection, *missing_reasons])
        return _failed_report(
            request,
            reason=reason,
            area_ha=query_area,
            params=params,
            methodology=methodology,
            computed_at=when,
            sources=sources,
            extra_warnings=remote_warnings,
        )

    # Строки синтетических частей добавляются в копию общей таблицы.
    table = _merge_baseline_tables(
        reference.baseline_table,
        [part.baseline_table for part in remote_parts],
    )

    parts = [
        _collect_part(
            str(raw["aoi_id"]),
            raw["geometry"],
            float(raw["area_ha"]),
            request,
            table,
            params,
            base,
        )
        for raw in raw_parts
    ]
    parts.extend(
        _collect_part(
            part.key,
            part.geometry,
            part.area_ha,
            request,
            table,
            params,
            part.data_dir,
        )
        for part in remote_parts
    )

    reasons: list[str] = []
    if params_fallback_reason:
        reasons.append(params_fallback_reason)
    reasons.extend(missing_reasons)
    # Падения сетевого конвейера видны в отчёте и понижают «ok» до «partial».
    reasons.extend(remote_reasons)
    for part in parts:
        reasons.extend(part.errors)
    forecast = request.year_end > CCI_LAST_YEAR
    dt = request.year_end - request.year_start
    # Защитная проверка длительности: запрос уже валидирован строго
    # (year_end > year_start), но прямой вызов calculate не должен падать 500.
    period_ok = dt > 0
    if forecast:
        reasons.insert(0, FORECAST_REASON)
    if not period_ok:
        reasons.append(
            f"нулевая длительность периода ({request.year_start}–{request.year_end}): "
            "единицы не рассчитываются"
        )

    # Изменения покрова — вспомогательный слой: их сбой не меняет Q/статус,
    # но причина должна быть видна в отчёте (и в логе), а не теряться молча.
    changes, changes_reasons = _change_features(
        parts, base, float(params.cf_agb)
    )
    reasons.extend(changes_reasons)

    base_ok = all(part.e_base is not None for part in parts)
    proj_ok = all(part.e_proj is not None for part in parts)
    stocks = _stocks_mapping(parts)
    stock_ok = stocks is not None
    missing = bool(missing_reasons)
    remote_incomplete = bool(remote_reasons)

    if (
        base_ok
        and proj_ok
        and stock_ok
        and not forecast
        and period_ok
        and not missing
        and not remote_incomplete
    ):
        status = ReportStatus.OK
        status_reason = None
    elif not base_ok and not proj_ok:
        status = ReportStatus.FAILED
        status_reason = "; ".join(dict.fromkeys(reasons)) or (
            "нет данных для базовой линии и наблюдаемого периода"
        )
    elif not base_ok:
        status = ReportStatus.FAILED
        status_reason = "; ".join(dict.fromkeys(reasons)) or (
            "базовая линия недоступна для запрошенного периода"
        )
    elif not proj_ok or not stock_ok or missing or remote_incomplete:
        status = ReportStatus.PARTIAL
        status_reason = "; ".join(dict.fromkeys(reasons)) or (
            "нет наблюдаемых данных CCI для части участков"
        )
    else:
        status = ReportStatus.PARTIAL
        status_reason = "; ".join(dict.fromkeys(reasons)) or FORECAST_REASON

    # Откат на дефолтные параметры виден и не выдаётся за полноценный расчёт.
    # Причины, уже собранные по ходу расчёта (например, недоступность
    # изменений), не затираются: они объединяются с причиной отката.
    if params_fallback and status is ReportStatus.OK:
        status = ReportStatus.PARTIAL
        status_reason = "; ".join(
            dict.fromkeys(item for item in (params_fallback_reason, *reasons) if item)
        ) or params_fallback_reason

    # Недоступность изменений не понижает статус: контракт разрешает
    # ``status_reason`` при ``ok``, поэтому причина просто добавляется.
    # При ``partial``/``failed`` она уже вошла в ``reasons`` выше.
    if changes_reasons and status is ReportStatus.OK:
        status_reason = "; ".join(
            dict.fromkeys(
                item for item in (status_reason, *changes_reasons) if item
            )
        )

    total_area = sum(part.area_ha for part in parts)
    e_base_total = (
        sum(part.e_base for part in parts if part.e_base is not None)
        if base_ok
        else None
    )
    e_proj_total = (
        sum(part.e_proj for part in parts if part.e_proj is not None)
        if proj_ok
        else None
    )

    uncertainty = _build_uncertainty(
        parts, request, params, e_proj_total, forecast, base
    )
    uncertainty_ok = uncertainty is not None
    if not uncertainty_ok:
        # Явная заглушка «данных нет»: не выдаём нулевой диапазон за сценарный.
        uncertainty = UncertaintyInfo(
            lower=0.0,
            upper=0.0,
            label="нет данных",
            is_scenario=False,
            unit=EMISSIONS_UNIT,
        )
        status_reason = "; ".join(
            item
            for item in (
                status_reason,
                "сценарная неопределённость недоступна: единицы не рассчитываются",
            )
            if item
        )
        if status is ReportStatus.OK:
            status = ReportStatus.PARTIAL

    units_computable = (
        base_ok and proj_ok and stock_ok and period_ok and uncertainty_ok
    )
    # Метрики E_proj/A/dt считаются и без сценарного диапазона; R/H/UNC/V
    # в этом случае остаются None, а единицы — нулевыми.
    units, units_result = _units_info(
        area_ha=total_area,
        dt=dt,
        e_base=e_base_total,
        e_proj=e_proj_total,
        uncertainty=uncertainty if uncertainty_ok else None,
        params=params,
        methodology=methodology,
    )

    # Причина отказа в единицах (R ≤ 0 / H/R ≥ 1 / H < 0) не теряется и при «ok».
    if (
        status in (ReportStatus.OK, ReportStatus.PARTIAL)
        and units_computable
        and units_result.Q == 0
        and units_result.note
    ):
        status_reason = "; ".join(
            item for item in (status_reason, units_result.note) if item
        )

    if status is not ReportStatus.OK and not status_reason:
        status_reason = "расчёт неполон: нет обязательных данных"

    stock = _build_stock(stocks)
    # Площадь входа: сумма пересечений с AOI, иначе площадь полигона запроса.
    input_area = total_area if total_area > 0 else query_area
    suitable_area = _suitable_area(parts, CCI_LAST_YEAR)
    if suitable_area is not None:
        stock.suitable_area_ha = suitable_area
        if input_area > 0:
            # Доля пригодных данных не может выйти за 0..1 (пиксельная площадь
            # CCI слегка отличается от площади пересечения полигонов).
            stock.suitable_data_share = min(1.0, max(0.0, suitable_area / input_area))
    yearly = _build_yearly(
        parts,
        stocks,
        request.year_start,
        request.year_end,
        params,
        # Наблюдённые точки 2019–2024 реальны и не зависят от Q/uncertainty:
        # при прогнозе ряд продлевается, даже если единицы не посчитались.
        extend=forecast,
    )

    # Пути из исключений остаются в логе; в отчёт идёт короткая причина.
    if status_reason:
        status_reason = _short_reason(status_reason)

    return Report(
        calc_id=calc_id or uuid4(),
        status=status,
        status_reason=status_reason,
        input=InputInfo(
            aoi_ids=requested_aoi_ids
            or sorted({part.aoi_id for part in parts}),
            area_ha=input_area,
            year_start=request.year_start,
            year_end=request.year_end,
            geometry=request.geometry,
        ),
        stock=stock,
        uncertainty=uncertainty,
        units=units,
        yearly=yearly,
        changes_geojson=changes,
        sources=sources,
        dates=_dates_info(methodology, when, request.year_end),
        params=_params_info(methodology, params),
        schema_version=SCHEMA_VERSION,
        # Предупреждения по площади и синтетическому остатку (обрезка по
        # покрытию, недоступные вспомогательные слои) — без дублей.
        warnings=_dedupe([*area_warnings(input_area), *remote_warnings]),
        methodology=_methodology_info(methodology),
    )


def _unavailable_reference_report(
    request: CalculateRequest,
    *,
    reason: str,
    computed_at: datetime,
) -> Report:
    """Валидный ``failed``-отчёт, когда справочников в БД не хватает.

    Считаем площадь запроса «по возможности»: геометрия может быть
    некорректной, но отчёт всё равно обязан остаться валидным по контракту.
    """
    area_ha = 1.0
    try:
        area_ha = polygon_area_ha(load_polygon(request.geometry.model_dump()))
    except Exception:  # площадь — необязательная деталь отчёта об отказе
        pass
    return _failed_report(
        request,
        reason=reason,
        area_ha=area_ha,
        params=Params(),
        methodology=None,
        computed_at=computed_at,
        sources=[
            SourceInfo(
                name=DB_SOURCE_NAME,
                version="недоступны",
                sha256="0" * 64,
                date=computed_at.date(),
                uri="db:reference",
            )
        ],
    )


def calculate_and_save(
    request: CalculateRequest,
    session: Session,
    **options: Any,
) -> Report:
    """Считает отчёт по справочникам из БД и сохраняет его в переданной сессии.

    Справочники читаются через :meth:`ReferenceData.from_db`; растры и прочие
    файлы — с диска по ``data_dir``. Если справочников в БД не хватает,
    возвращается валидный ``failed``-отчёт с причиной (не исключение и не 500).

    Сессией управляет вызывающий код (dependency API или тестовая фикстура):
    функция только делает ``flush`` через репозиторий, коммит — на вызывающем.
    Если для входа уже есть запись (идемпотентность по хешу), возвращается
    сохранённый отчёт с тем же ``calc_id``.

    Сессия передаётся и в :func:`calculate` — там она используется **только**
    для журнала скачанных фрагментов (``data_fragment``) при расчёте
    «остатка» вне AOI; без сессии расчёт остаётся без обращений к БД.
    """
    reference = options.pop("reference", None)
    session_hash = options.pop("session_hash", None)
    when = options.get("computed_at") or datetime.now(timezone.utc)

    if reference is None:
        try:
            reference = ReferenceData.from_db(
                session, data_dir=options.get("data_dir")
            )
        except ReferenceDataUnavailable as exc:
            logger.warning("справочники в БД недоступны: %s", exc)
            report = _unavailable_reference_report(
                request, reason=exc.reason, computed_at=when
            )
            return _save_report(report, session, session_hash=session_hash)
    report = calculate(request, reference=reference, session=session, **options)
    return _save_report(report, session, session_hash=session_hash)


def _save_report(
    report: Report, session: Session, *, session_hash: str | None = None
) -> Report:
    """Сохраняет отчёт через репозиторий и возвращает актуальную версию.

    Перед записью сессия восстанавливается, если прошлые ошибки (например,
    провенанс фрагмента с FK на отсутствующий источник) оставили её в
    состоянии ``PendingRollback``: отчёт важнее журнала фрагментов.
    """
    _restore_session(session)
    stored_id = repository.save_calc(
        report.model_dump(mode="json"), session=session, session_hash=session_hash
    )
    stored = repository.get_calc(stored_id, session=session)
    if stored and stored.get("report"):
        try:
            return Report.model_validate(stored["report"])
        except Exception:
            pass
    try:
        return report.model_copy(update={"calc_id": UUID(str(stored_id))})
    except (ValueError, TypeError):
        return report


__all__ = ["calculate", "calculate_and_save"]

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

import json
import math
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from functools import lru_cache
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
from app.core.baseline import BaselineError, load_baseline_table
from app.core.catalog import load_catalog, sha256_file
from app.core.changes import changes_features
from app.core.geometry import load_polygon, polygon_area_ha, split_by_aoi
from app.core.params import load_params
from app.core.report import build_stock_info, build_yearly_series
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
from scripts.carbon_units import (
    Params,
    Part,
    Result,
    baseline_emissions,
    calc_units,
)

# Имена файлов методики и данных внутри каталога данных.
AREAS_FILENAME = "areas.geojson"
BASELINE_RELPATH = "methodology/baseline.csv"
PARAMS_RELPATH = "methodology/parameters.csv"
CATALOG_FILENAME = "file_catalog.csv"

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


# --------------------------------------------------------------------------
# Промежуточные структуры
# --------------------------------------------------------------------------


@dataclass
class _PartData:
    """Данные одной части запроса (пересечение с AOI)."""

    aoi_id: str
    geometry: BaseGeometry
    area_ha: float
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
        price_low=getattr(methodology, "price_low", None),
        price_base=getattr(methodology, "price_base", None),
        price_high=getattr(methodology, "price_high", None),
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


def _catalog_index(catalog: Any) -> dict[str, dict[str, Any]]:
    """Каталог в виде ``{relative_path: запись}`` для быстрого поиска."""
    if catalog is None:
        return {}
    return {
        str(row["relative_path"]): row
        for row in catalog.to_dict("records")
        if row.get("relative_path") is not None
    }


def _build_sources(
    aoi_ids: Sequence[str],
    *,
    data_dir: Path,
    catalog_path: str | Path | None,
    baseline_path: Path,
    params_path: Path,
    computed_at: datetime,
) -> list[SourceInfo]:
    """Источники расчёта: SHA-256 и версии из каталога файлов.

    Для каждого AOI берутся граничные годы CCI (2019 и 2024), плюс строки
    ``baseline.csv`` и ``parameters.csv``. При отсутствии каталога хеши
    считаются по самим файлам методики, чтобы контракт (минимум один
    источник) оставался выполнимым.
    """
    try:
        catalog = _catalog_index(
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
    ) -> None:
        digest = str(sha256 or "").lower()
        if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            return
        entry_date = _parse_date(when, fallback_date)
        key = (name, str(version or ""), digest, entry_date)
        if key in seen:
            return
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

    for relative, name in (
        (BASELINE_RELPATH, "Базовая линия методики (baseline.csv)"),
        (PARAMS_RELPATH, "Параметры методики (parameters.csv)"),
    ):
        row = catalog.get(relative)
        if row is not None:
            add(name, row.get("product_version"), row.get("sha256"),
                row.get("retrieved_or_created_date"))

    # Страховка: без каталога хешируем сами файлы методики.
    if not entries:
        for path, name in (
            (params_path, "Параметры методики (parameters.csv)"),
            (baseline_path, "Базовая линия методики (baseline.csv)"),
        ):
            try:
                digest = sha256_file(path)
            except OSError:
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


@lru_cache(maxsize=16)
def _cached_changes(
    aoi_id: str, geometry_wkb_hex: str, data_dir_key: str, cf: float
) -> tuple[dict[str, Any], ...]:
    """Изменения покрова AOI по пересечению с запросом (кэш на процесс).

    ``cf`` входит в ключ, потому что от него зависит оценка ΔC по событиям:
    смена параметра методики не должна отдавать результат старого расчёта.
    ``data_dir_key`` разводит каталоги данных. Исключения не кэшируются:
    ``lru_cache`` запоминает только успешный результат, поэтому временный
    сбой чтения не «залипает» навсегда.
    """
    geometry = _geometry_from_wkb(geometry_wkb_hex)
    return tuple(
        changes_features(
            aoi_id,
            geometry,
            years=CHANGES_YEARS,
            data_dir=data_dir_key,
        )
    )


@lru_cache(maxsize=64)
def _cached_stock_series(
    aoi_id: str,
    year_start: int,
    year_end: int,
    geometry_wkb_hex: str,
    data_dir_key: str,
    cf: float,
) -> tuple[YearlyStock, ...]:
    """Наблюдаемый ряд CCI ``year_start..year_end`` (кэш по AOI/геометрии/CF)."""
    geometry = _geometry_from_wkb(geometry_wkb_hex)
    return tuple(
        stock_series(
            aoi_id,
            range(year_start, year_end + 1),
            polygon=geometry,
            data_dir=data_dir_key,
            cf=cf,
        )
    )


@lru_cache(maxsize=64)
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
    geometry = _geometry_from_wkb(geometry_wkb_hex)
    return uncertainty_range(
        aoi_id,
        year_start,
        year_end,
        polygon=geometry,
        data_dir=data_dir_key,
        cf=cf,
        c_to_co2=c_to_co2,
    )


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
) -> ChangesFeatureCollection:
    """GeoJSON изменений: только свойства S8, без выдуманной геометрии.

    ``changes_features`` возвращает лишь ``properties`` (площадь события,
    даты, ΔC). Реальной геометрии событий нет, поэтому у фич
    ``geometry = None``, а площадь читается из ``properties.area_ha``:
    подставлять сюда полигон всей части запроса нельзя.
    """
    features: list[ChangeFeature] = []
    for part in parts:
        if part.geometry.geom_type not in ("Polygon", "MultiPolygon"):
            continue
        try:
            raw = _cached_changes(
                part.aoi_id, part.geometry.wkb_hex, str(data_dir), float(cf)
            )
        except Exception:  # изменения — вспомогательные данные, расчёт не рушим
            continue
        for properties in raw:
            try:
                model = ChangeProperties.model_validate(properties)
            except Exception:
                continue
            features.append(
                ChangeFeature(
                    geometry=None,
                    properties=model,
                )
            )
    return ChangesFeatureCollection(features=features)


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
    part = _PartData(aoi_id=aoi_id, geometry=geometry, area_ha=area_ha)

    try:
        part.series = _observed_series(aoi_id, geometry, data_dir, params.cf_agb)
        first = part.series[CCI_FIRST_YEAR].carbon_tc_ha
        last = part.series[CCI_LAST_YEAR].carbon_tc_ha
        part.growth = (last - first) / (CCI_LAST_YEAR - CCI_FIRST_YEAR)
    except (StockError, OSError, rasterio.errors.RasterioError) as exc:
        part.errors.append(f"{aoi_id}: нет данных ESA CCI Biomass ({exc})")

    try:
        part.e_base = baseline_emissions(
            [Part(aoi_id, area_ha, request.year_start, request.year_end)],
            table,
            params,
        )
    except BaselineError as exc:
        part.errors.append(f"{aoi_id}: {exc}")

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


def _build_yearly(
    parts: Sequence[_PartData],
    stocks: Mapping[str, Sequence[YearlyStock]] | None,
    year_end: int,
    params: Params,
    *,
    extend: bool,
) -> YearlySeries:
    """Годовой ряд: наблюдения 2019–2024 и (при прогнозе) сценарий до ``year_end``.

    Первая точка ряда имеет нулевые ``delta_tc_ha``/``emissions_t_co2e``;
    накопленные величины лежат отдельно и не смешиваются с годовыми.
    Без наблюдений ряд пуст — подставлять нулевые годы не нужно.
    """
    if stocks is None:
        return YearlySeries(
            points=[],
            cumulative_delta_tc_ha=0.0,
            cumulative_emissions_t_co2e=0.0,
        )

    try:
        observed = build_yearly_series(stocks, c_to_co2=params.c_to_co2)
    except StockError:
        return YearlySeries(
            points=[],
            cumulative_delta_tc_ha=0.0,
            cumulative_emissions_t_co2e=0.0,
        )

    points = list(observed.points)
    first_total = sum(part.series[CCI_FIRST_YEAR].total_tc for part in parts)
    last_total = sum(part.series[CCI_LAST_YEAR].total_tc for part in parts)
    total_area = sum(part.area_ha for part in parts)
    prev_stock = points[-1].stock_tc_ha
    prev_total = last_total

    if extend and year_end > CCI_LAST_YEAR:
        for year in range(CCI_LAST_YEAR + 1, year_end + 1):
            total = sum(part.total_tc(year) or 0.0 for part in parts)
            raw_stock = total / total_area if total_area > 0 else 0.0
            # Клампим один раз: и в точке, и в накопленном prev_stock, иначе
            # delta не равна разности соседних stock на границе нуля.
            stock_tc_ha = max(0.0, raw_stock)
            points.append(
                YearlyPoint(
                    year=year,
                    stock_tc_ha=stock_tc_ha,
                    delta_tc_ha=stock_tc_ha - prev_stock,
                    emissions_t_co2e=-(total - prev_total) * params.c_to_co2,
                )
            )
            prev_stock = stock_tc_ha
            prev_total = total
        last_total = prev_total

    return YearlySeries(
        points=points,
        cumulative_delta_tc_ha=points[-1].stock_tc_ha - points[0].stock_tc_ha,
        cumulative_emissions_t_co2e=-(last_total - first_total) * params.c_to_co2,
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
                str(data_dir),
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


def _units_info(
    *,
    area_ha: float,
    dt: int,
    e_base: float | None,
    e_proj: float | None,
    uncertainty: UncertaintyInfo,
    params: Params,
) -> tuple[UnitsInfo, Result]:
    """Единицы ``Q`` по ``calc_units``; при неполных данных — нули."""
    if e_base is None or e_proj is None:
        result = Result(0, note="нет обязательных данных для расчёта единиц")
        return UnitsInfo(potential_units=0), result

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
    units = UnitsInfo(
        potential_units=int(result.Q),
        buffer_t_co2e=result.B if result.R_adj is not None else None,
        r_adj_t_co2e=result.R_adj,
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
        status_reason=reason,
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
    )


# --------------------------------------------------------------------------
# Публичный расчёт
# --------------------------------------------------------------------------


def calculate(
    request: CalculateRequest,
    *,
    data_dir: str | Path | None = None,
    baseline_path: str | Path | None = None,
    params_path: str | Path | None = None,
    areas_path: str | Path | None = None,
    catalog_path: str | Path | None = None,
    computed_at: datetime | None = None,
    calc_id: UUID | None = None,
) -> Report:
    """Считает отчёт по валидированному запросу, не обращаясь к БД.

    Возвращает всегда валидный ``Report``: ошибки данных отражаются в
    ``status``/``status_reason``, а не исключениями. Параметры ``*_path``
    позволяют подменить файлы данных в тестах.
    """
    base = _resolve_data_dir(data_dir)
    baseline_file = _resolve_path(baseline_path, base, BASELINE_RELPATH)
    params_file = _resolve_path(params_path, base, PARAMS_RELPATH)
    when = computed_at or datetime.now(timezone.utc)

    try:
        methodology = load_params(str(params_file))
    except (OSError, KeyError, ValueError):
        methodology = None
    # parameters.csv читается один раз за запрос; откат на дефолты помечается.
    params = _load_methodology(methodology)
    params_fallback = methodology is None

    requested_aoi_ids = list(request.aoi_ids or [])
    requested_set = set(requested_aoi_ids)

    try:
        query = load_polygon(request.geometry.model_dump())
        query_area = polygon_area_ha(query)
    except Exception as exc:  # некорректная геометрия не должна ломать API
        sources = _build_sources(
            requested_aoi_ids,
            data_dir=base,
            catalog_path=catalog_path,
            baseline_path=baseline_file,
            params_path=params_file,
            computed_at=when,
        )
        return _failed_report(
            request,
            reason=f"некорректная геометрия запроса: {exc}",
            area_ha=1.0,
            params=params,
            methodology=methodology,
            computed_at=when,
            sources=sources,
        )

    try:
        aoi_geometries = _load_aoi_geometries(base, areas_path)
    except Exception as exc:
        sources = _build_sources(
            requested_aoi_ids,
            data_dir=base,
            catalog_path=catalog_path,
            baseline_path=baseline_file,
            params_path=params_file,
            computed_at=when,
        )
        return _failed_report(
            request,
            reason=f"не удалось прочитать полигоны AOI: {exc}",
            area_ha=query_area,
            params=params,
            methodology=methodology,
            computed_at=when,
            sources=sources,
        )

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
    missing_reasons: list[str] = []
    for aoi_id in sorted(requested_set - known_aoi_ids):
        missing_reasons.append(f"AOI {aoi_id} отсутствует в areas.geojson")
    for aoi_id in sorted((requested_set & known_aoi_ids) - part_aoi_ids):
        missing_reasons.append(
            f"полигон запроса не пересекается с AOI {aoi_id}"
        )

    sources = _build_sources(
        [str(part["aoi_id"]) for part in raw_parts] or requested_aoi_ids,
        data_dir=base,
        catalog_path=catalog_path,
        baseline_path=baseline_file,
        params_path=params_file,
        computed_at=when,
    )

    if not raw_parts:
        no_intersection = (
            "полигон запроса не пересекается ни с одним AOI из "
            "areas.geojson; расчёт единиц невозможен"
        )
        return _failed_report(
            request,
            reason="; ".join([no_intersection, *missing_reasons]),
            area_ha=query_area,
            params=params,
            methodology=methodology,
            computed_at=when,
            sources=sources,
        )

    try:
        table = load_baseline_table(str(baseline_file))
    except (OSError, BaselineError, ValueError) as exc:
        return _failed_report(
            request,
            reason=f"не удалось прочитать таблицу базовой линии: {exc}",
            area_ha=sum(float(part["area_ha"]) for part in raw_parts),
            params=params,
            methodology=methodology,
            computed_at=when,
            sources=sources,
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

    reasons: list[str] = []
    if params_fallback:
        reasons.append(
            "parameters.csv недоступен: используются значения параметров "
            "по умолчанию"
        )
    reasons.extend(missing_reasons)
    for part in parts:
        reasons.extend(part.errors)
    forecast = request.year_end > CCI_LAST_YEAR
    period_ok = request.year_end > request.year_start
    if forecast:
        reasons.insert(0, FORECAST_REASON)
    if not period_ok:
        reasons.append(
            f"нулевая длительность периода ({request.year_start}–{request.year_end}): "
            "единицы не рассчитываются"
        )

    base_ok = all(part.e_base is not None for part in parts)
    proj_ok = all(part.e_proj is not None for part in parts)
    stocks = _stocks_mapping(parts)
    stock_ok = stocks is not None
    missing = bool(missing_reasons)

    if base_ok and proj_ok and stock_ok and not forecast and period_ok and not missing:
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
    elif not proj_ok or not stock_ok or missing:
        status = ReportStatus.PARTIAL
        status_reason = "; ".join(dict.fromkeys(reasons)) or (
            "нет наблюдаемых данных CCI для части участков"
        )
    else:
        status = ReportStatus.PARTIAL
        status_reason = "; ".join(dict.fromkeys(reasons)) or FORECAST_REASON

    # Откат на дефолтные параметры виден и при успешном расчёте.
    if params_fallback and status is ReportStatus.OK:
        status_reason = (
            "parameters.csv недоступен: используются значения параметров "
            "по умолчанию"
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
    if uncertainty_ok:
        units, units_result = _units_info(
            area_ha=total_area,
            dt=request.year_end - request.year_start,
            e_base=e_base_total,
            e_proj=e_proj_total,
            uncertainty=uncertainty,
            params=params,
        )
    else:
        units_result = Result(0)
        units = UnitsInfo(potential_units=0)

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
    yearly = _build_yearly(
        parts,
        stocks,
        request.year_end,
        params,
        extend=units_computable and forecast,
    )
    changes = _change_features(parts, base, float(params.cf_agb))

    return Report(
        calc_id=calc_id or uuid4(),
        status=status,
        status_reason=status_reason,
        input=InputInfo(
            aoi_ids=requested_aoi_ids
            or sorted({part.aoi_id for part in parts}),
            area_ha=total_area if total_area > 0 else query_area,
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
    )


def calculate_and_save(
    request: CalculateRequest,
    session: Session,
    **options: Any,
) -> Report:
    """Считает отчёт и сохраняет его через репозиторий в переданной сессии.

    Сессией управляет вызывающий код (dependency API или тестовая фикстура):
    функция только делает ``flush`` через репозиторий, коммит — на вызывающем.
    Если для входа уже есть запись (идемпотентность по хешу), возвращается
    сохранённый отчёт с тем же ``calc_id``.
    """
    report = calculate(request, **options)
    stored_id = repository.save_calc(
        report.model_dump(mode="json"), session=session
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

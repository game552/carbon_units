"""Сборка полей контракта ``stock``, ``yearly`` и технических метрик из
наблюдаемых запасов.

Модуль тонкий: он не читает растры и не считает сценарную неопределённость —
эти поля принимаются снаружи (срез S7). На вход подаются уже посчитанные
``YearlyStock`` (см. :mod:`app.core.stock`), на выходе — модели контракта
:mod:`app.api.schemas.report`.

Помимо блоков отчёта модуль владеет двумя вспомогательными функциями:
:func:`dedupe_sources` (дедупликация провенанса с учётом ``uri``) и
:func:`build_units_metrics` (технические величины ``E_proj/A/dt``).

Накопленные величины остаются в отдельных полях ``YearlySeries`` и не
смешиваются с годовыми точками.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date

from app.api.schemas.report import (
    AoiStock,
    SourceInfo,
    StockInfo,
    YearlyPoint,
    YearlySeries,
)
from app.core.stock import (
    CURRENT_YEAR,
    DEFAULT_C_TO_CO2,
    StockError,
    YearlyStock,
)
from scripts.carbon_units import Params

# Обозначение единственного участка, когда передан плоский ряд без aoi_id.
_SINGLE_SERIES_KEY = "AOI"


def _as_mapping(
    stocks: Mapping[str, Sequence[YearlyStock]] | Sequence[YearlyStock],
) -> dict[str, Sequence[YearlyStock]]:
    """Приводит вход к словарю «участок → годовой ряд»."""
    if isinstance(stocks, Mapping):
        result = {str(aoi_id): series for aoi_id, series in stocks.items()}
    else:
        result = {_SINGLE_SERIES_KEY: stocks}
    if not result:
        raise StockError("пустой набор участков: нечего собирать в отчёт")
    return result


def _index_by_year(series: Sequence[YearlyStock], aoi_id: str) -> dict[int, YearlyStock]:
    """Индексирует ряд одного участка по году, отвергая дубли и пустоту."""
    index: dict[int, YearlyStock] = {}
    for stock in series:
        if stock.year in index:
            raise StockError(f"{aoi_id}: год {stock.year} встречается дважды")
        index[stock.year] = stock
    if not index:
        raise StockError(f"{aoi_id}: пустой годовой ряд")
    return index


def _aggregate_year(
    indexes: Mapping[str, Mapping[int, YearlyStock]], year: int
) -> tuple[float, float]:
    """Суммарные масса углерода и площадь по всем участкам за год."""
    missing = [aoi_id for aoi_id, index in indexes.items() if year not in index]
    if missing:
        raise StockError(
            f"год {year} отсутствует у участков: {', '.join(sorted(missing))}"
        )
    total_tc = sum(index[year].total_tc for index in indexes.values())
    total_area = sum(index[year].area_ha for index in indexes.values())
    if total_area <= 0:
        raise StockError(f"суммарная площадь за {year} год равна нулю")
    return total_tc, total_area


def build_stock_info(
    stocks: Mapping[str, Sequence[YearlyStock]] | Sequence[YearlyStock],
    *,
    year: int = CURRENT_YEAR,
) -> StockInfo:
    """Собирает ``StockInfo`` на отчётный год (по умолчанию 2024).

    ``current_tc_ha`` — средневзвешенный по площади запас по всем участкам
    (``Σ C / Σ A``), ``by_aoi`` — значения по каждому участку.
    """
    mapping = _as_mapping(stocks)
    indexes = {
        aoi_id: _index_by_year(series, aoi_id)
        for aoi_id, series in mapping.items()
    }
    total_tc, total_area = _aggregate_year(indexes, year)

    by_aoi = [
        AoiStock(
            aoi_id=aoi_id,
            current_tc_ha=index[year].carbon_tc_ha,
            area_ha=index[year].area_ha,
            total_tc=index[year].total_tc,
        )
        for aoi_id, index in sorted(indexes.items())
    ]
    return StockInfo(
        current_tc_ha=total_tc / total_area,
        year=year,
        pool="AGB",
        total_tc=total_tc,
        by_aoi=by_aoi,
    )


def build_yearly_series(
    stocks: Mapping[str, Sequence[YearlyStock]] | Sequence[YearlyStock],
    *,
    c_to_co2: float = DEFAULT_C_TO_CO2,
) -> YearlySeries:
    """Собирает ``YearlySeries`` с годовыми точками и отдельным накопленным.

    Годовые точки агрегируются по всем участкам (сумма масс, взвешенный запас
    на гектар). ``delta_tc_ha`` и ``emissions_t_co2e`` первой точки — нули,
    для остальных — прирост относительно предыдущего года.
    ``cumulative_*`` — изменение от первого года ряда к последнему.
    """
    mapping = _as_mapping(stocks)
    indexes = {
        aoi_id: _index_by_year(series, aoi_id)
        for aoi_id, series in mapping.items()
    }
    year_sets = {tuple(sorted(index)) for index in indexes.values()}
    if len(year_sets) != 1:
        raise StockError("годовые ряды участков не совпадают по набору лет")
    years = list(next(iter(year_sets)))

    points: list[YearlyPoint] = []
    prev_carbon: float | None = None
    prev_total: float | None = None
    for year in years:
        total_tc, total_area = _aggregate_year(indexes, year)
        carbon_tc_ha = total_tc / total_area
        if prev_carbon is None:
            delta_tc_ha = 0.0
            emissions = 0.0
        else:
            delta_tc_ha = carbon_tc_ha - prev_carbon
            emissions = -(total_tc - prev_total) * c_to_co2
        points.append(
            YearlyPoint(
                year=year,
                stock_tc_ha=carbon_tc_ha,
                delta_tc_ha=delta_tc_ha,
                emissions_t_co2e=emissions,
            )
        )
        prev_carbon = carbon_tc_ha
        prev_total = total_tc

    first_total, first_area = _aggregate_year(indexes, years[0])
    last_total, last_area = _aggregate_year(indexes, years[-1])
    return YearlySeries(
        points=points,
        cumulative_delta_tc_ha=last_total / last_area - first_total / first_area,
        cumulative_emissions_t_co2e=-(last_total - first_total) * c_to_co2,
    )


def dedupe_sources(*groups: Sequence[SourceInfo]) -> list[SourceInfo]:
    """Объединяет провенанс и убирает дубли по (name, version, sha256, date, uri).

    ``uri`` входит в ключ, чтобы источники с одинаковыми именем, версией,
    хэшем и датой, но разными URL (например, зеркала одного продукта), не
    схлопывались в один. Отсутствующий ``uri`` (``None``) нормализуется в
    пустую строку, чтобы записи без URL по-прежнему дедуплицировались.
    """
    result: list[SourceInfo] = []
    seen: set[tuple[str, str, str, date, str]] = set()
    for group in groups:
        for source in group:
            key = (
                source.name,
                source.version,
                source.sha256.lower(),
                source.date,
                source.uri or "",
            )
            if key in seen:
                continue
            seen.add(key)
            result.append(source)
    return result


def build_units_metrics(
    e_proj: float | None,
    area_ha: float,
    dt: int,
    params: Params,
) -> dict[str, float | None]:
    """Технические величины из ``E_proj``, не зависящие от неопределённости.

    ``dt`` влияет только на удельную годовую величину ``e_t_co2e_ha_yr``;
    ``delta_c_tc_total`` выводится из одного ``E_proj``, а ``delta_c_tc_ha``
    зависит от площади ``A`` (но не от ``dt``). Недоступность сценарного
    диапазона эти величины не обнуляет. При неположительных ``A``/``dt``
    соответствующие удельные величины — ``None``.
    """
    if e_proj is None:
        return {}
    positive_area = area_ha > 0
    positive_dt = dt > 0
    e_per_ha_year = (
        e_proj / (area_ha * dt) if positive_area and positive_dt else None
    )
    delta_total = -e_proj / params.c_to_co2
    delta_ha = delta_total / area_ha if positive_area else None
    return {
        "e_t_co2e_ha_yr": e_per_ha_year,
        "delta_c_tc_total": delta_total,
        "delta_c_tc_ha": delta_ha,
    }

"""Схемы ответов SQL-аналитики по сохранённым расчётам (E5).

Все модели строгие (``extra="forbid"``): набор полей ответа фиксирован.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class StatusCounts(_StrictModel):
    """Счётчики расчётов по статусам."""

    ok: int = 0
    partial: int = 0
    failed: int = 0


class SummaryResponse(_StrictModel):
    """Сводка по всем сохранённым расчётам."""

    calcs_total: int
    by_status: StatusCounts
    potential_units_total: int
    potential_units_by_status: StatusCounts
    area_ha_total: float
    area_ha_avg: float | None = None
    aoi_count: int
    first_calc_at: datetime | None = None
    last_calc_at: datetime | None = None


class AoiStat(_StrictModel):
    """Агрегаты по одному участку AOI."""

    aoi_id: str
    calcs: int
    ok_calcs: int
    partial_calcs: int
    failed_calcs: int
    potential_units_sum: int
    observed_calcs: int
    observed_area_ha: float
    total_tc_sum: float
    current_tc_ha_weighted: float | None = None


class AoiStatsResponse(_StrictModel):
    """Страница статистики по AOI."""

    items: list[AoiStat]
    total: int
    limit: int
    offset: int


class YearlyStat(_StrictModel):
    """Агрегаты по одному году годового ряда."""

    year: int
    calcs: int
    avg_stock_tc_ha: float | None = None
    delta_tc_ha_sum: float
    emissions_t_co2e_sum: float


class ChangesStat(_StrictModel):
    """Агрегаты изменений по причине (``cause_status``).

    ``cause_status`` — свободная строка из сохранённых данных: SQL-аналитика
    группирует фактические значения (обычно ``confirmed``/``not_established``),
    а не ограничивает их enum'ом.
    """

    cause_status: str | None = None
    events: int
    calcs: int
    area_ha_sum: float
    delta_c_tc_sum: float
    share_of_total_avg: float | None = None


class ChangesTotals(_StrictModel):
    """Итоги по всем событиям изменений."""

    events: int
    calcs: int
    area_ha_sum: float
    delta_c_tc_sum: float


class ChangesStatsResponse(_StrictModel):
    """Статистика изменений: разбивка по причинам и итоги."""

    items: list[ChangesStat]
    totals: ChangesTotals


__all__ = [
    "AoiStat",
    "AoiStatsResponse",
    "ChangesStat",
    "ChangesStatsResponse",
    "ChangesTotals",
    "StatusCounts",
    "SummaryResponse",
    "YearlyStat",
]

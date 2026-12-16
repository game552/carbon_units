"""SQL-аналитика по нормализованным таблицам сохранённых расчётов (E5).

Модуль агрегирует данные из ``calc`` и ``calc_*`` на стороне БД через
``select``/``join``/``func``: строки целиком в Python не загружаются.
Пустая БД даёт нули, пустые списки и ``None`` для дат и средних.

Важно про атрибуцию: ``aoi_stats`` считает ``potential_units_sum`` по
участкам, поэтому расчёт с несколькими AOI учитывается в каждом из них.
Сумма по AOI может превышать ``summary()["potential_units_total"]`` —
это атрибуция, а не сумма уникальных единиц.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from app.db import models

# Допустимые статусы расчёта (порядок фиксирован для стабильных ответов).
_STATUSES = ("ok", "partial", "failed")


def _session_condition(column: Any, session_hash: str | None) -> Any:
    """Видимость записей сессии: свои или без владельца (старые)."""
    if session_hash is None:
        return None
    return or_(column == session_hash, column.is_(None))


def _zero_status_counts() -> dict[str, int]:
    """Словарь счётчиков по статусам, заполненный нулями."""
    return {status: 0 for status in _STATUSES}


def summary(session: Session, session_hash: str | None = None) -> dict[str, Any]:
    """Сводка по расчётам сессии: количество, статусы, единицы, площади, AOI, даты."""
    owner = _session_condition(models.Calc.session_hash, session_hash)

    totals_stmt = select(
        func.count(models.Calc.calc_id),
        func.coalesce(func.sum(models.Calc.area_ha), 0.0),
        func.avg(models.Calc.area_ha),
        func.min(models.Calc.created_at),
        func.max(models.Calc.created_at),
    )
    if owner is not None:
        totals_stmt = totals_stmt.where(owner)
    totals = session.execute(totals_stmt).one()
    calcs_total, area_total, area_avg, first_at, last_at = totals

    by_status = _zero_status_counts()
    status_stmt = select(models.Calc.status, func.count(models.Calc.calc_id)).group_by(
        models.Calc.status
    )
    if owner is not None:
        status_stmt = status_stmt.where(owner)
    for status, count in session.execute(status_stmt):
        if status in by_status:
            by_status[status] = int(count or 0)

    # Внешнее соединение: расчёт без блока units (например, failed) даёт 0.
    units_by_status = _zero_status_counts()
    units_stmt = (
        select(
            models.Calc.status,
            func.coalesce(func.sum(models.CalcUnits.potential_units), 0),
        )
        .select_from(models.Calc)
        .outerjoin(models.CalcUnits, models.CalcUnits.calc_id == models.Calc.calc_id)
        .group_by(models.Calc.status)
    )
    if owner is not None:
        units_stmt = units_stmt.where(owner)
    for status, total in session.execute(units_stmt):
        if status in units_by_status:
            units_by_status[status] = int(total or 0)

    potential_stmt = (
        select(func.coalesce(func.sum(models.CalcUnits.potential_units), 0))
        .select_from(models.CalcUnits)
        .join(models.Calc, models.Calc.calc_id == models.CalcUnits.calc_id)
    )
    if owner is not None:
        potential_stmt = potential_stmt.where(owner)
    potential_total = session.scalar(potential_stmt)

    aoi_stmt = (
        select(func.count(func.distinct(models.CalcInputAoi.aoi_id)))
        .select_from(models.CalcInputAoi)
        .join(models.Calc, models.Calc.calc_id == models.CalcInputAoi.calc_id)
    )
    if owner is not None:
        aoi_stmt = aoi_stmt.where(owner)
    aoi_count = session.scalar(aoi_stmt)

    return {
        "calcs_total": int(calcs_total or 0),
        "by_status": by_status,
        "potential_units_total": int(potential_total or 0),
        "potential_units_by_status": units_by_status,
        "area_ha_total": float(area_total or 0.0),
        "area_ha_avg": float(area_avg) if area_avg is not None else None,
        "aoi_count": int(aoi_count or 0),
        "first_calc_at": first_at,
        "last_calc_at": last_at,
    }


def aoi_stats(
    session: Session,
    limit: int = 50,
    offset: int = 0,
    session_hash: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Статистика по AOI с пагинацией (``items``, ``total``).

    AOI берётся из ``calc_input_aoi`` (включая неизвестные справочнику).
    ``potential_units_sum`` — атрибуция: Q расчёта с несколькими AOI
    учитывается в каждом из них, поэтому сумма по AOI может превышать
    ``summary()["potential_units_total"]``.

    Площадь и запас берутся из ``calc_stock_by_aoi``, если строки есть;
    иначе — из ``calc``/``calc_stock`` (для multi-AOI без разбивки это
    атрибуция общего значения, а не уникальная доля).
    """
    if limit <= 0:
        raise ValueError("limit должен быть положительным")
    if offset < 0:
        raise ValueError("offset не может быть отрицательным")

    # Уникальные пары (расчёт, AOI): защита от дублей в input.aoi_ids.
    pairs = (
        select(
            models.CalcInputAoi.calc_id.label("calc_id"),
            models.CalcInputAoi.aoi_id.label("aoi_id"),
        )
        .distinct()
        .subquery("pairs")
    )

    area_expr = func.coalesce(models.CalcStockByAoi.area_ha, models.Calc.area_ha)
    current_expr = func.coalesce(
        models.CalcStockByAoi.current_tc_ha, models.CalcStock.current_tc_ha
    )
    total_tc_expr = func.coalesce(
        models.CalcStockByAoi.total_tc, models.CalcStock.total_tc, 0.0
    )
    valid_weight = current_expr.is_not(None) & area_expr.is_not(None)
    numerator = func.sum(case((valid_weight, current_expr * area_expr), else_=None))
    denominator = func.sum(case((valid_weight, area_expr), else_=None))
    weighted = numerator / denominator

    owner = _session_condition(models.Calc.session_hash, session_hash)
    stmt = (
        select(
            pairs.c.aoi_id,
            func.count(pairs.c.calc_id).label("calcs"),
            func.sum(case((models.Calc.status == "ok", 1), else_=0)).label(
                "ok_calcs"
            ),
            func.sum(case((models.Calc.status == "partial", 1), else_=0)).label(
                "partial_calcs"
            ),
            func.sum(case((models.Calc.status == "failed", 1), else_=0)).label(
                "failed_calcs"
            ),
            func.coalesce(
                func.sum(models.CalcUnits.potential_units), 0
            ).label("potential_units_sum"),
            func.sum(case((models.Calc.status == "ok", 1), else_=0)).label(
                "observed_calcs"
            ),
            func.coalesce(
                func.sum(
                    case((models.Calc.status == "ok", area_expr), else_=0.0)
                ),
                0.0,
            ).label("observed_area_ha"),
            func.coalesce(func.sum(total_tc_expr), 0.0).label("total_tc_sum"),
            func.coalesce(weighted, func.avg(current_expr)).label(
                "current_tc_ha_weighted"
            ),
        )
        .select_from(pairs)
        .join(models.Calc, models.Calc.calc_id == pairs.c.calc_id)
        .outerjoin(models.CalcUnits, models.CalcUnits.calc_id == pairs.c.calc_id)
        .outerjoin(
            models.CalcStockByAoi,
            (models.CalcStockByAoi.calc_id == pairs.c.calc_id)
            & (models.CalcStockByAoi.aoi_id == pairs.c.aoi_id),
        )
        .outerjoin(models.CalcStock, models.CalcStock.calc_id == pairs.c.calc_id)
    )
    if owner is not None:
        stmt = stmt.where(owner)
    stmt = (
        stmt.group_by(pairs.c.aoi_id)
        .order_by(pairs.c.aoi_id)
        .limit(limit)
        .offset(offset)
    )
    rows = session.execute(stmt).all()

    total_stmt = (
        select(func.count(func.distinct(models.CalcInputAoi.aoi_id)))
        .select_from(models.CalcInputAoi)
        .join(models.Calc, models.Calc.calc_id == models.CalcInputAoi.calc_id)
    )
    if owner is not None:
        total_stmt = total_stmt.where(owner)
    total = session.scalar(total_stmt)

    items = [
        {
            "aoi_id": row.aoi_id,
            "calcs": int(row.calcs or 0),
            "ok_calcs": int(row.ok_calcs or 0),
            "partial_calcs": int(row.partial_calcs or 0),
            "failed_calcs": int(row.failed_calcs or 0),
            "potential_units_sum": int(row.potential_units_sum or 0),
            "observed_calcs": int(row.observed_calcs or 0),
            "observed_area_ha": float(row.observed_area_ha or 0.0),
            "total_tc_sum": float(row.total_tc_sum or 0.0),
            "current_tc_ha_weighted": (
                float(row.current_tc_ha_weighted)
                if row.current_tc_ha_weighted is not None
                else None
            ),
        }
        for row in rows
    ]
    return items, int(total or 0)


def yearly_stats(
    session: Session, session_hash: str | None = None
) -> list[dict[str, Any]]:
    """Годовой ряд по расчётам сессии: количество, средний запас, суммы изменений."""
    owner = _session_condition(models.Calc.session_hash, session_hash)
    stmt = (
        select(
            models.CalcYearly.year,
            func.count(models.CalcYearly.calc_id).label("calcs"),
            func.avg(models.CalcYearly.stock_tc_ha).label("avg_stock_tc_ha"),
            func.coalesce(func.sum(models.CalcYearly.delta_tc_ha), 0.0).label(
                "delta_tc_ha_sum"
            ),
            func.coalesce(
                func.sum(models.CalcYearly.emissions_t_co2e), 0.0
            ).label("emissions_t_co2e_sum"),
        )
        .select_from(models.CalcYearly)
        .join(models.Calc, models.Calc.calc_id == models.CalcYearly.calc_id)
    )
    if owner is not None:
        stmt = stmt.where(owner)
    stmt = stmt.group_by(models.CalcYearly.year).order_by(models.CalcYearly.year)
    return [
        {
            "year": int(row.year),
            "calcs": int(row.calcs or 0),
            "avg_stock_tc_ha": (
                float(row.avg_stock_tc_ha)
                if row.avg_stock_tc_ha is not None
                else None
            ),
            "delta_tc_ha_sum": float(row.delta_tc_ha_sum or 0.0),
            "emissions_t_co2e_sum": float(row.emissions_t_co2e_sum or 0.0),
        }
        for row in session.execute(stmt)
    ]


def changes_stats(
    session: Session, session_hash: str | None = None
) -> dict[str, Any]:
    """Статистика изменений сессии по ``cause_status`` и итоги по событиям."""
    owner = _session_condition(models.Calc.session_hash, session_hash)
    stmt = (
        select(
            models.CalcChange.cause_status,
            func.count().label("events"),
            func.count(func.distinct(models.CalcChange.calc_id)).label("calcs"),
            func.coalesce(func.sum(models.CalcChange.area_ha), 0.0).label(
                "area_ha_sum"
            ),
            func.coalesce(func.sum(models.CalcChange.delta_c_tc), 0.0).label(
                "delta_c_tc_sum"
            ),
            func.avg(models.CalcChange.share_of_total).label("share_of_total_avg"),
        )
        .select_from(models.CalcChange)
        .join(models.Calc, models.Calc.calc_id == models.CalcChange.calc_id)
    )
    if owner is not None:
        stmt = stmt.where(owner)
    stmt = stmt.group_by(models.CalcChange.cause_status).order_by(
        func.count().desc(),
        func.coalesce(models.CalcChange.cause_status, "").asc(),
    )
    items = [
        {
            "cause_status": row.cause_status,
            "events": int(row.events or 0),
            "calcs": int(row.calcs or 0),
            "area_ha_sum": float(row.area_ha_sum or 0.0),
            "delta_c_tc_sum": float(row.delta_c_tc_sum or 0.0),
            "share_of_total_avg": (
                float(row.share_of_total_avg)
                if row.share_of_total_avg is not None
                else None
            ),
        }
        for row in session.execute(stmt)
    ]

    totals_stmt = (
        select(
            func.count(),
            func.count(func.distinct(models.CalcChange.calc_id)),
            func.coalesce(func.sum(models.CalcChange.area_ha), 0.0),
            func.coalesce(func.sum(models.CalcChange.delta_c_tc), 0.0),
        )
        .select_from(models.CalcChange)
        .join(models.Calc, models.Calc.calc_id == models.CalcChange.calc_id)
    )
    if owner is not None:
        totals_stmt = totals_stmt.where(owner)
    totals = session.execute(totals_stmt).one()

    return {
        "items": items,
        "totals": {
            "events": int(totals[0] or 0),
            "calcs": int(totals[1] or 0),
            "area_ha_sum": float(totals[2] or 0.0),
            "delta_c_tc_sum": float(totals[3] or 0.0),
        },
    }


__all__ = [
    "aoi_stats",
    "changes_stats",
    "summary",
    "yearly_stats",
]

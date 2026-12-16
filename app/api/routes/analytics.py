"""Ручки SQL-аналитики по сохранённым расчётам (E5).

Все ответы строятся из агрегатов БД и валидируются схемами
:mod:`app.api.schemas.analytics`. Ошибки обрабатываются штатным
обработчиком FastAPI (без трейсбеков в ответе).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import get_session, get_session_hash
from app.api.schemas.analytics import (
    AoiStat,
    AoiStatsResponse,
    ChangesStat,
    ChangesStatsResponse,
    ChangesTotals,
    SummaryResponse,
    YearlyStat,
)
from app.db import analytics

router = APIRouter(prefix="/analytics", tags=["analytics"])


@router.get(
    "/summary",
    response_model=SummaryResponse,
    summary="Сводка аналитики",
    description="Агрегаты по всем сохранённым расчётам и их статусам.",
)
def get_summary(
    session: Session = Depends(get_session),
    session_hash: str = Depends(get_session_hash),
) -> SummaryResponse:
    """Возвращает сводку по расчётам сессии."""
    return SummaryResponse(**analytics.summary(session, session_hash=session_hash))


@router.get(
    "/aoi",
    response_model=AoiStatsResponse,
    summary="Статистика по AOI",
    description=(
        "Агрегаты по участкам из входных данных расчётов; "
        "Q multi-AOI расчёта атрибутируется каждому участку."
    ),
)
def get_aoi_stats(
    limit: int = Query(50, ge=1, le=200, description="Размер страницы"),
    offset: int = Query(0, ge=0, description="Смещение"),
    session: Session = Depends(get_session),
    session_hash: str = Depends(get_session_hash),
) -> AoiStatsResponse:
    """Возвращает страницу статистики по AOI."""
    items, total = analytics.aoi_stats(
        session, limit=limit, offset=offset, session_hash=session_hash
    )
    return AoiStatsResponse(
        items=[AoiStat(**item) for item in items],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/yearly",
    response_model=list[YearlyStat],
    summary="Годовой ряд",
    description="Агрегаты по годам из таблицы ``calc_yearly``.",
)
def get_yearly_stats(
    session: Session = Depends(get_session),
    session_hash: str = Depends(get_session_hash),
) -> list[YearlyStat]:
    """Возвращает агрегаты по годам, отсортированные по году."""
    return [
        YearlyStat(**row)
        for row in analytics.yearly_stats(session, session_hash=session_hash)
    ]


@router.get(
    "/changes",
    response_model=ChangesStatsResponse,
    summary="Статистика изменений",
    description="Разбивка событий изменений по причине и итоги.",
)
def get_changes_stats(
    session: Session = Depends(get_session),
    session_hash: str = Depends(get_session_hash),
) -> ChangesStatsResponse:
    """Возвращает статистику изменений по ``cause_status``."""
    data = analytics.changes_stats(session, session_hash=session_hash)
    return ChangesStatsResponse(
        items=[ChangesStat(**item) for item in data["items"]],
        totals=ChangesTotals(**data["totals"]),
    )

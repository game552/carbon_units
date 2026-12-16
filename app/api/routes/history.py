"""Списки для фронтенда: история расчётов и доступные AOI."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import get_session, get_session_hash
from app.api.schemas.lists import AoiInfo, AoiList, CalcList, CalcSummary
from app.db import repository
from app.service.aoi_service import list_aois

router = APIRouter(tags=["справочники"])


@router.get(
    "/calcs",
    response_model=CalcList,
    summary="История расчётов",
    description="Сохранённые отчёты из БД, новые сверху; фильтр по статусу и пагинация.",
)
def list_calculations(
    limit: int = Query(50, ge=1, le=200, description="Размер страницы"),
    offset: int = Query(0, ge=0, description="Смещение"),
    status: str | None = Query(
        None, pattern="^(ok|partial|failed)$", description="Фильтр по статусу"
    ),
    session: Session = Depends(get_session),
    session_hash: str = Depends(get_session_hash),
) -> CalcList:
    """Возвращает страницу истории расчётов и общее число записей."""
    rows, total = repository.list_calcs(
        limit=limit,
        offset=offset,
        status=status,
        session=session,
        session_hash=session_hash,
    )

    items: list[CalcSummary] = []
    for row in rows:
        report = row.get("report") or {}
        input_info = report.get("input") or {}
        units = report.get("units") or {}
        created_at = row.get("created_at")
        if isinstance(created_at, datetime) and created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        items.append(
            CalcSummary(
                calc_id=row["calc_id"],
                status=row["status"],
                status_reason=row.get("status_reason"),
                created_at=created_at,
                area_ha=input_info.get("area_ha"),
                aoi_ids=list(input_info.get("aoi_ids") or []),
                year_start=input_info.get("year_start"),
                year_end=input_info.get("year_end"),
                potential_units=int(units.get("potential_units") or 0),
            )
        )

    return CalcList(items=items, total=total, limit=limit, offset=offset)


@router.get(
    "/aoi",
    response_model=AoiList,
    summary="Доступные участки",
    description=(
        "Полигоны AOI из справочников БД с площадью; "
        "при пустых справочниках — пустой список."
    ),
)
def list_available_aois(session: Session = Depends(get_session)) -> AoiList:
    """Справочник AOI для формы нового расчёта (источник — БД)."""
    return AoiList(items=[AoiInfo(**item) for item in list_aois(session=session)])

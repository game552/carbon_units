"""Маршруты асинхронных заданий расчёта (E4).

``POST /calculate/async`` ставит задание в очередь, ``GET /jobs`` и
``GET /jobs/{job_id}`` отдают его состояние. Задания исполняет in-process
воркер (см. :mod:`app.api.main`); здесь только БД и HTTP.
"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, status as http_status
from sqlalchemy.orm import Session

from app.api.deps import get_session, get_session_hash
from app.api.schemas.jobs import JobInfo, JobList
from app.db import repository

router = APIRouter(tags=["задания"])


def _as_utc(value: datetime | None) -> datetime | None:
    """Naive UTC из БД -> aware UTC (как в истории расчётов)."""
    if isinstance(value, datetime) and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _job_info(job: dict) -> JobInfo:
    """Словарь задания -> схема ответа с нормализованными метками времени."""
    return JobInfo(
        job_id=job["job_id"],
        status=job["status"],
        calc_id=job.get("calc_id"),
        error=job.get("error"),
        created_at=_as_utc(job.get("created_at")),
        started_at=_as_utc(job.get("started_at")),
        finished_at=_as_utc(job.get("finished_at")),
    )


@router.get(
    "/jobs",
    response_model=JobList,
    summary="Список заданий",
    description="Асинхронные задания расчёта, новые сверху; пагинация.",
)
def list_jobs(
    limit: int = Query(50, ge=1, le=200, description="Размер страницы"),
    offset: int = Query(0, ge=0, description="Смещение"),
    session: Session = Depends(get_session),
    session_hash: str = Depends(get_session_hash),
) -> JobList:
    """Возвращает страницу заданий и общее число записей."""
    rows, total = repository.list_jobs(
        limit=limit, offset=offset, session=session, session_hash=session_hash
    )
    return JobList(
        items=[_job_info(row) for row in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/jobs/{job_id}",
    response_model=JobInfo,
    summary="Состояние задания",
)
def read_job(
    job_id: str,
    session: Session = Depends(get_session),
    session_hash: str = Depends(get_session_hash),
) -> JobInfo:
    """Возвращает задание или 404, если ``job_id`` неизвестен."""
    job = repository.get_job(job_id, session=session, session_hash=session_hash)
    if job is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="Задание с указанным job_id не найдено",
        )
    return _job_info(job)

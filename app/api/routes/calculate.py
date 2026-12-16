"""Маршруты расчёта (срез S10): реальное расчётное ядро и БД.

``POST /calculate`` запускает :func:`app.service.calc_service.calculate_and_save`
и сохраняет отчёт в БД; ``GET /calc/{calc_id}`` читает сохранённый отчёт.
Сессия приходит из зависимости :func:`app.api.deps.get_session` — в тестах
она подменяется in-memory SQLite, поэтому боевая БД не создаётся.

Ошибки данных не выходят трейсбеком: сервис возвращает отчёт со статусом
``failed``/``partial``; неожидаемые сбои превращаются в HTTP 500 с общим
описанием.
"""

from __future__ import annotations

import logging
import threading
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status as http_status
from sqlalchemy.orm import Session

from app.api.deps import get_session, get_session_hash
from app.api.schemas.jobs import JobCreated
from app.api.schemas.report import Report
from app.api.schemas.request import CalculateRequest
from app.core import settings
from app.db import repository
from app.service.calc_service import calculate_and_save

router = APIRouter(tags=["расчёт"])

# Логгер маршрутов: сбои коммита не должны теряться молча.
logger = logging.getLogger(__name__)

# Общий текст для неожидаемых сбоев: наружу не уходят трейсбеки.
INTERNAL_ERROR = "внутренняя ошибка расчёта"

# Проверка лимитов и вставка задания — одна критическая секция процесса,
# чтобы параллельные запросы не обходили лимит очереди.
# shortcut: блокировка в пределах одного процесса; при нескольких воркерах
# API понадобится атомарная транзакция/блокировка в БД.
_ASYNC_QUEUE_LOCK = threading.Lock()


@router.post(
    "/calculate",
    response_model=Report,
    summary="Запустить расчёт",
    description=(
        "Считает базовую линию, наблюдаемые выбросы, запас, единицы и "
        "сохраняет отчёт в БД. Ошибки данных отражаются в статусе отчёта."
    ),
)
def start_calculation(
    payload: CalculateRequest,
    session: Session = Depends(get_session),
    session_hash: str = Depends(get_session_hash),
) -> Report:
    """Считает отчёт по запросу и сохраняет его через репозиторий."""
    try:
        report = calculate_and_save(payload, session, session_hash=session_hash)
        # Коммит до ответа: клиент получает отчёт только после записи в БД.
        session.commit()
        return report
    except HTTPException:
        raise
    except repository.CalcConflict as exc:
        # Конфликт calc_id/хеша: из API достижим только при гонке записей,
        # но ответ должен быть 409, а не общий 500.
        try:
            session.rollback()
        except Exception:
            logger.exception("не удалось откатить сессию расчёта")
        logger.warning("конфликт сохранения расчёта: %s", exc)
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except Exception as exc:  # неожидаемый сбой — 500 без трейсбека наружу
        try:
            session.rollback()
        except Exception:  # откат не должен маскировать исходную ошибку
            logger.exception("не удалось откатить сессию расчёта")
        logger.exception("ошибка расчёта или коммита")
        raise HTTPException(
            status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=INTERNAL_ERROR,
        ) from exc


@router.post(
    "/calculate/async",
    response_model=JobCreated,
    status_code=http_status.HTTP_202_ACCEPTED,
    summary="Поставить расчёт в очередь",
    description=(
        "Валидирует запрос, создаёт задание ``queued`` и сразу возвращает "
        "``job_id``. Результат — в ``GET /jobs/{job_id}``."
    ),
)
def start_calculation_async(
    payload: CalculateRequest,
    session: Session = Depends(get_session),
    session_hash: str = Depends(get_session_hash),
) -> JobCreated:
    """Ставит расчёт в очередь и возвращает идентификатор задания."""
    if not settings.job_worker_enabled():
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="воркер заданий выключен (JOB_WORKER_ENABLED=0)",
        )
    with _ASYNC_QUEUE_LOCK:
        if repository.count_pending_jobs(session=session) >= settings.max_queued_jobs():
            raise HTTPException(
                status_code=http_status.HTTP_429_TOO_MANY_REQUESTS,
                detail="очередь заданий переполнена, попробуйте позже",
            )
        if repository.count_pending_jobs(
            session=session, session_hash=session_hash
        ) >= settings.max_queued_jobs_per_session():
            raise HTTPException(
                status_code=http_status.HTTP_429_TOO_MANY_REQUESTS,
                detail="слишком много активных заданий для этой сессии",
            )
        job = repository.create_job(
            payload.model_dump(mode="json"),
            session=session,
            session_hash=session_hash,
        )
        session.commit()
    return JobCreated(job_id=job["job_id"], status=job["status"])


@router.get(
    "/calc/{calc_id}",
    response_model=Report,
    summary="Получить отчёт по идентификатору",
)
def read_calculation(
    calc_id: UUID,
    session: Session = Depends(get_session),
    session_hash: str = Depends(get_session_hash),
) -> Report:
    """Возвращает сохранённый отчёт или 404, если ``calc_id`` неизвестен."""
    stored = repository.get_calc(
        str(calc_id), session=session, session_hash=session_hash
    )
    if stored is None or not stored.get("report"):
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="Отчёт с указанным calc_id не найден",
        )
    try:
        return Report.model_validate(stored["report"])
    except Exception as exc:
        raise HTTPException(
            status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="сохранённый отчёт повреждён",
        ) from exc

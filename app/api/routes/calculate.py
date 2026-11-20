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
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status as http_status
from sqlalchemy.orm import Session

from app.api.deps import get_session
from app.api.schemas.report import Report
from app.api.schemas.request import CalculateRequest
from app.db import repository
from app.service.calc_service import calculate_and_save

router = APIRouter(tags=["расчёт"])

# Логгер маршрутов: сбои коммита не должны теряться молча.
logger = logging.getLogger(__name__)

# Общий текст для неожидаемых сбоев: наружу не уходят трейсбеки.
INTERNAL_ERROR = "внутренняя ошибка расчёта"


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
) -> Report:
    """Считает отчёт по запросу и сохраняет его через репозиторий."""
    try:
        report = calculate_and_save(payload, session)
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


@router.get(
    "/calc/{calc_id}",
    response_model=Report,
    summary="Получить отчёт по идентификатору",
)
def read_calculation(
    calc_id: UUID,
    session: Session = Depends(get_session),
) -> Report:
    """Возвращает сохранённый отчёт или 404, если ``calc_id`` неизвестен."""
    stored = repository.get_calc(str(calc_id), session=session)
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

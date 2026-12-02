"""Точка входа FastAPI-приложения (срез S2, ядро подключено в S10).

Модуль собирает API: подключает роутеры и задаёт заголовок OpenAPI.
``POST /calculate`` выполняет сквозной расчёт, ``GET /calc/{calc_id}``
читает сохранённый отчёт из БД.

На старте приложения справочники из ``app/data`` догружаются в БД
автоматически (если они неполны). Авто-сидинг отключается переменной
окружения ``AUTO_SEED_REFERENCE=0``; сбой загрузки логируется и не роняет
приложение.
"""

from __future__ import annotations

import logging
import os
import threading
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI

from app.api.routes import analytics, calculate, coverage, health, history, jobs
from app.api.schemas.request import CalculateRequest
from app.core import settings
from app.db import repository
from app.db.session import get_default_session_factory
from app.service.calc_service import calculate_and_save

# Переменная окружения для отключения авто-сидинга справочников.
AUTO_SEED_ENV = "AUTO_SEED_REFERENCE"

logger = logging.getLogger(__name__)


def _auto_seed_reference() -> None:
    """Догружает справочники на старте, если они неполны (best effort)."""
    if os.environ.get(AUTO_SEED_ENV, "1") == "0":
        return
    try:
        if repository.is_reference_complete():
            return
        result = repository.ensure_reference_data()
        if result["complete"]:
            logger.info(
                "справочники загружены автоматически: %s", result["counts"]
            )
        else:
            logger.warning(
                "после авто-сидинга справочники неполны: %s", result["counts"]
            )
    except Exception:
        # Нет данных/БД или схема не готова — приложение всё равно поднимается.
        logger.exception(
            "не удалось автоматически загрузить справочники; "
            "приложение продолжит работу"
        )


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Жизненный цикл приложения: авто-сидинг и воркер заданий (E4)."""
    _auto_seed_reference()
    worker = _start_job_worker()
    try:
        yield
    finally:
        if worker is not None:
            worker_stop, worker_thread = worker
            worker_stop.set()
            worker_thread.join(timeout=30)


# ------------------------- in-process воркер заданий -------------------------


def run_once(session_factory=None) -> bool:
    """Обрабатывает одно ``queued``-задание.

    Возвращает ``True``, если задание было взято. Тесты передают собственную
    фабрику (in-memory SQLite) и подменяют :func:`calculate_and_save`.
    """
    factory = session_factory or get_default_session_factory()
    session = factory()
    try:
        job = repository.claim_next_job(session=session)
        if job is None:
            session.rollback()
            return False
        session.commit()
        try:
            payload = CalculateRequest.model_validate_json(job["request_json"])
            report = calculate_and_save(
                payload,
                session,
                max_area_ha=settings.remote_max_area_ha_async(),
                max_parts=settings.remote_max_parts_async(),
                max_tiles=settings.remote_max_tiles_async(),
            )
            status = getattr(report, "status", None)
            failed = getattr(status, "value", status) == "failed"
            repository.finish_job(
                job["job_id"],
                calc_id=str(report.calc_id),
                error=(
                    getattr(report, "status_reason", None)
                    or "расчёт завершён со статусом failed"
                )
                if failed
                else None,
                session=session,
            )
            session.commit()
        except Exception as exc:  # сбой задания не должен ронять воркер
            session.rollback()
            logger.exception("задание %s завершилось ошибкой", job["job_id"])
            repository.finish_job(
                job["job_id"], error=str(exc) or repr(exc), session=session
            )
            session.commit()
        return True
    finally:
        session.close()


def _job_worker_loop(stop: threading.Event) -> None:
    """Один поток: берёт задания по одному, между пустыми опросами спит."""
    try:
        repository.requeue_running()
    except Exception:
        logger.exception("не удалось вернуть зависшие задания в очередь")
    while not stop.is_set():
        try:
            processed = run_once()
        except Exception:
            logger.exception("сбой воркера заданий")
            processed = False
        if not processed:
            stop.wait(settings.job_poll_seconds())


def _start_job_worker() -> tuple[threading.Event, threading.Thread] | None:
    """Запускает daemon-поток воркера, если он включён; иначе ``None``."""
    if not settings.job_worker_enabled():
        return None
    stop = threading.Event()
    thread = threading.Thread(
        target=_job_worker_loop,
        args=(stop,),
        name="job-worker",
        daemon=True,
    )
    thread.start()
    return stop, thread


app = FastAPI(
    title="Потенциальные углеродные единицы — API",
    description=(
        "API расчёта базовой линии и потенциальных углеродных единиц. "
        "Расчёт выполняется по методике проекта, отчёты сохраняются в БД."
    ),
    version="0.1.0",
    lifespan=lifespan,
)

app.include_router(health.router)
app.include_router(calculate.router)
app.include_router(jobs.router)
app.include_router(history.router)
app.include_router(analytics.router)
app.include_router(coverage.router)


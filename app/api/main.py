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

import base64
import logging
import os
import secrets
import threading
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.api.routes import analytics, calculate, coverage, health, history, jobs
from app.api.schemas.request import CalculateRequest
from app.core import settings
from app.core.redact import short_reason
from app.db import repository
from app.db.session import get_default_session_factory
from app.service import remote_part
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
    """Жизненный цикл приложения: авто-сидинг, retention и воркер (E4)."""
    _auto_seed_reference()
    _prune_history_on_start()
    _cleanup_requests_on_start()
    worker = _start_job_worker()
    try:
        yield
    finally:
        if worker is not None:
            worker_stop, worker_thread, worker_state = worker
            worker_stop.set()
            worker_thread.join(timeout=settings.job_shutdown_timeout())
            job_id = worker_state.current_job_id
            if worker_thread.is_alive() and job_id:
                # Поток не успел завершиться: помечаем задание failed, а не
                # queued — иначе после рестарта оно выполнилось бы повторно.
                try:
                    finished = repository.finish_job(
                        job_id, error="остановка сервиса"
                    )
                    if finished is not None:
                        logger.warning(
                            "задание %s не завершилось за %s с; помечено failed",
                            job_id,
                            settings.job_shutdown_timeout(),
                        )
                except Exception:
                    logger.exception(
                        "не удалось пометить задание %s failed при остановке", job_id
                    )


def _prune_history_on_start() -> None:
    """Best-effort retention истории на старте (если включён)."""
    days = settings.history_retention_days()
    if days <= 0:
        return
    try:
        result = repository.prune_history(days)
        logger.info("retention %s дн.: удалено %s", days, result)
    except Exception:
        logger.exception("не удалось применить retention истории")


def _cleanup_requests_on_start() -> None:
    """Best-effort очистка устаревших каталогов ``REQUESTS_DIR`` на старте."""
    try:
        removed = remote_part._cleanup_stale_requests()
        if removed:
            logger.info(
                "очищено устаревших каталогов запросов: %s", len(removed)
            )
            try:
                deleted = repository.delete_data_fragments(
                    [path.name for path in removed]
                )
                if deleted:
                    logger.info(
                        "удалено устаревших записей провенанса: %s", deleted
                    )
            except Exception:
                logger.warning(
                    "не удалось удалить провенанс удалённых каталогов запросов"
                )
    except Exception:
        logger.exception("не удалось очистить устаревшие каталоги запросов")


# ------------------------- in-process воркер заданий -------------------------


class _WorkerState:
    """Разделяемое состояние воркера: ``job_id``, который сейчас выполняется."""

    def __init__(self) -> None:
        self.current_job_id: str | None = None


def run_once(session_factory=None, state: _WorkerState | None = None) -> bool:
    """Обрабатывает одно ``queued``-задание.

    Возвращает ``True``, если задание было взято. Тесты передают собственную
    фабрику (in-memory SQLite) и подменяют :func:`calculate_and_save`.
    ``state`` нужен воркеру, чтобы при остановке знать текущее задание.
    """
    factory = session_factory or get_default_session_factory()
    session = factory()
    try:
        job = repository.claim_next_job(session=session)
        if job is None:
            session.rollback()
            return False
        session.commit()
        if state is not None:
            state.current_job_id = job["job_id"]
        try:
            payload = CalculateRequest.model_validate_json(job["request_json"])
            options = {
                "max_area_ha": settings.remote_max_area_ha_async(),
                "max_parts": settings.remote_max_parts_async(),
                "max_tiles": settings.remote_max_tiles_async(),
            }
            if job.get("session_hash"):
                options["session_hash"] = job["session_hash"]
            report = calculate_and_save(payload, session, **options)
            status = getattr(report, "status", None)
            failed = getattr(status, "value", status) == "failed"
            finished = repository.finish_job(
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
            if finished is None:
                # Задание уже завершено другим владельцем (остановка сервиса):
                # не сохраняем расчёт, иначе статус и результат разойдутся.
                session.rollback()
            else:
                session.commit()
        except Exception as exc:  # сбой задания не должен ронять воркер
            session.rollback()
            logger.exception("задание %s завершилось ошибкой", job["job_id"])
            # В БД — короткая причина без путей/SAS; полный текст в логе.
            finished = repository.finish_job(
                job["job_id"],
                error=short_reason(str(exc) or repr(exc)),
                session=session,
            )
            if finished is None:
                session.rollback()
            else:
                session.commit()
        finally:
            if state is not None:
                state.current_job_id = None
        return True
    finally:
        session.close()


def _job_worker_loop(stop: threading.Event, state: _WorkerState) -> None:
    """Один поток: берёт задания по одному, между пустыми опросами спит."""
    try:
        # Crash-recovery: только при старте процесса возвращаем зависшие.
        repository.requeue_running()
    except Exception:
        logger.exception("не удалось вернуть зависшие задания в очередь")
    while not stop.is_set():
        try:
            processed = run_once(state=state)
        except Exception:
            logger.exception("сбой воркера заданий")
            processed = False
        if not processed:
            stop.wait(settings.job_poll_seconds())


def _start_job_worker() -> tuple[
    threading.Event, threading.Thread, _WorkerState
] | None:
    """Запускает daemon-поток воркера, если он включён; иначе ``None``."""
    if not settings.job_worker_enabled():
        return None
    stop = threading.Event()
    state = _WorkerState()
    thread = threading.Thread(
        target=_job_worker_loop,
        args=(stop, state),
        name="job-worker",
        daemon=True,
    )
    thread.start()
    return stop, thread, state


app = FastAPI(
    title="Потенциальные углеродные единицы — API",
    description=(
        "API расчёта базовой линии и потенциальных углеродных единиц. "
        "Расчёт выполняется по методике проекта, отчёты сохраняются в БД."
    ),
    version="0.1.0",
    lifespan=lifespan,
)

def _basic_auth_ok(request: Request, user: str, password: str) -> bool:
    """Проверяет HTTP Basic-заголовок за постоянное время."""
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("basic "):
        return False
    try:
        decoded = base64.b64decode(header[6:].strip(), validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return False
    got_user, sep, got_password = decoded.partition(":")
    if not sep:
        return False
    return secrets.compare_digest(
        got_user.encode("utf-8"), user.encode("utf-8")
    ) and secrets.compare_digest(
        got_password.encode("utf-8"), password.encode("utf-8")
    )


@app.middleware("http")
async def _require_basic_auth(request: Request, call_next):
    """Необязательный Basic auth (``API_AUTH_USER``/``API_AUTH_PASSWORD``)."""
    user = settings.api_auth_user()
    password = settings.api_auth_password()
    if (user or password) and request.url.path != "/health":
        if not (user and password) or not _basic_auth_ok(request, user, password):
            return JSONResponse(
                status_code=401,
                content={"detail": "требуется аутентификация"},
                headers={"WWW-Authenticate": 'Basic realm="carbon-units"'},
            )
    return await call_next(request)


app.include_router(health.router)
app.include_router(calculate.router)
app.include_router(jobs.router)
app.include_router(history.router)
app.include_router(analytics.router)
app.include_router(coverage.router)


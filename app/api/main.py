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
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI

from app.api.routes import analytics, calculate, coverage, health, history
from app.db import repository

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
    """Жизненный цикл приложения: авто-сидинг справочников на старте."""
    _auto_seed_reference()
    yield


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
app.include_router(history.router)
app.include_router(analytics.router)
app.include_router(coverage.router)


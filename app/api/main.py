"""Точка входа FastAPI-приложения (срез S2, ядро подключено в S10).

Модуль собирает API: подключает роутеры и задаёт заголовок OpenAPI.
``POST /calculate`` выполняет сквозной расчёт, ``GET /calc/{calc_id}``
читает сохранённый отчёт из БД.
"""

from __future__ import annotations

from fastapi import FastAPI

from app.api.routes import calculate, health, history

app = FastAPI(
    title="Потенциальные углеродные единицы — API",
    description=(
        "API расчёта базовой линии и потенциальных углеродных единиц. "
        "Расчёт выполняется по методике проекта, отчёты сохраняются в БД."
    ),
    version="0.1.0",
)

app.include_router(health.router)
app.include_router(calculate.router)
app.include_router(history.router)

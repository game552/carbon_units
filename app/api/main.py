"""Точка входа FastAPI-приложения (срез S2).

Модуль собирает каркас API: подключает роутеры и задаёт заголовок OpenAPI.
Реальное расчётное ядро ещё не подключено — ``POST /calculate`` отвечает
заглушкой со статусом ``partial``.
"""

from __future__ import annotations

from fastapi import FastAPI

from app.api.routes import calculate, health

app = FastAPI(
    title="Потенциальные углеродные единицы — API",
    description=(
        "API расчёта базовой линии и потенциальных углеродных единиц. "
        "Текущая версия — каркас: расчётное ядро ещё не подключено."
    ),
    version="0.1.0",
)

app.include_router(health.router)
app.include_router(calculate.router)

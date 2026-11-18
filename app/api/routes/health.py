"""Служебные маршруты API (срез S2)."""

from __future__ import annotations

from fastapi import APIRouter

router = APIRouter(tags=["служебные"])


@router.get("/health", summary="Проверка живости сервиса")
def health() -> dict[str, str]:
    """Возвращает фиксированный статус, если приложение поднялось."""
    return {"status": "ok"}

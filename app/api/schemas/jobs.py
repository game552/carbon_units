"""Схемы асинхронных заданий расчёта (E4).

Контракт ``Report`` 1.2 не меняется: здесь только метаданные задания.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class JobCreated(_StrictModel):
    """Ответ ``POST /calculate/async``: идентификатор и статус задания."""

    job_id: str
    status: str


class JobInfo(_StrictModel):
    """Состояние задания расчёта."""

    job_id: str
    status: str
    calc_id: str | None = None
    error: str | None = None
    created_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None


class JobList(_StrictModel):
    """Страница заданий (новые сверху)."""

    items: list[JobInfo] = Field(default_factory=list)
    total: int = 0
    limit: int = 50
    offset: int = 0

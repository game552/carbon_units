"""Схемы списков: история расчётов и справочник AOI (новые ручки фронта)."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.api.schemas.report import GeoJsonGeometry


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class CalcSummary(_StrictModel):
    """Краткая карточка сохранённого расчёта для списка."""

    calc_id: UUID
    status: str
    status_reason: str | None = None
    created_at: datetime | None = None
    area_ha: float | None = None
    aoi_ids: list[str] = Field(default_factory=list)
    year_start: int | None = None
    year_end: int | None = None
    potential_units: int = 0


class CalcList(_StrictModel):
    """Страница истории расчётов."""

    items: list[CalcSummary]
    total: int
    limit: int
    offset: int


class AoiInfo(_StrictModel):
    """Участок AOI с площадью и геометрией для карты."""

    aoi_id: str
    area_ha: float
    geometry: GeoJsonGeometry | None = None


class AoiList(_StrictModel):
    """Доступные участки из areas.geojson."""

    items: list[AoiInfo]

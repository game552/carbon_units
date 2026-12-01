"""Схема запроса на расчёт (срез S2).

Описывает только тело ``POST /calculate``: геометрия участка, годы расчёта
и, опционально, идентификаторы AOI. Никакой бизнес-логики здесь нет.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.api.schemas.report import GeoJsonGeometry

# Предел числа вершин геометрии: защита синхронного расчёта от огромных
# полигонов (сетевые лимиты площади проверяются отдельно).
MAX_GEOMETRY_POINTS = 200_000


def _count_points(value: object) -> int:
    """Число координатных пар в произвольно вложенном GeoJSON-массиве."""
    if not isinstance(value, list):
        return 0
    if len(value) >= 2 and all(
        isinstance(item, (int, float)) and not isinstance(item, bool)
        for item in value[:2]
    ):
        return 1
    return sum(_count_points(item) for item in value)


class CalculateRequest(BaseModel):
    """Тело запроса на расчёт потенциальных углеродных единиц."""

    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
    )

    geometry: GeoJsonGeometry = Field(description="Геометрия участка: Polygon или MultiPolygon")
    year_start: int = Field(ge=1900, le=2100, description="Первый год расчёта")
    year_end: int = Field(ge=1900, le=2100, description="Последний год расчёта")
    aoi_ids: list[str] | None = Field(
        default=None,
        min_length=1,
        description="Идентификаторы AOI; если не заданы — подставляет заглушка",
    )

    @model_validator(mode="after")
    def _check_consistency(self) -> "CalculateRequest":
        # Период строгий (year_end > year_start): расчёт с dt = 0 не имеет
        # смысла, поэтому он отвергается валидацией, а не даёт partial-отчёт.
        if self.year_end <= self.year_start:
            raise ValueError("year_end должен быть больше year_start")
        if not self.geometry.coordinates:
            raise ValueError("geometry.coordinates не может быть пустым")
        points = _count_points(self.geometry.coordinates)
        if points > MAX_GEOMETRY_POINTS:
            raise ValueError(
                f"геометрия содержит {points} вершин: лимит {MAX_GEOMETRY_POINTS}"
            )
        if self.aoi_ids is not None:
            if any(not aoi for aoi in self.aoi_ids):
                raise ValueError("идентификаторы AOI не могут быть пустыми")
            if len(set(self.aoi_ids)) != len(self.aoi_ids):
                raise ValueError("идентификаторы AOI не должны повторяться")
        return self

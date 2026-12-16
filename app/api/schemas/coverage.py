"""Схемы покрытия источников: ``GET /coverage`` (bbox) и ``POST /coverage``.

Контракт согласован с фронтендом: bbox — ``[west, south, east, north]``
в EPSG:4326, продукты перечислены в фиксированном порядке реестра.
``POST /coverage`` принимает реальную GeoJSON-геометрию (``Polygon`` или
``MultiPolygon``), а не только прямоугольник.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.fields import FieldInfo

from app.api.schemas.report import (
    MAX_GEOMETRY_POINTS,
    GeoJsonGeometry,
    count_geometry_points,
)


def _bbox_field() -> FieldInfo:
    """Описание bbox-поля (``FieldInfo`` нельзя переиспользовать между моделями)."""
    return Field(
        min_length=4,
        max_length=4,
        description="Bbox [west, south, east, north] в EPSG:4326",
    )


class CoverageRequest(BaseModel):
    """Тело ``POST /coverage``: реальная геометрия запроса."""

    model_config = ConfigDict(extra="forbid")

    geometry: GeoJsonGeometry = Field(
        description="GeoJSON-геометрия Polygon/MultiPolygon в EPSG:4326"
    )

    @model_validator(mode="after")
    def _check_geometry(self) -> "CoverageRequest":
        if not self.geometry.coordinates:
            raise ValueError("geometry.coordinates не может быть пустым")
        points = count_geometry_points(self.geometry.coordinates)
        if points > MAX_GEOMETRY_POINTS:
            raise ValueError(
                f"геометрия содержит {points} вершин: лимит {MAX_GEOMETRY_POINTS}"
            )
        return self


class CoverageProduct(BaseModel):
    """Доступность одного продукта для запрошенной территории."""

    model_config = ConfigDict(extra="forbid")

    source_id: str = Field(description="Идентификатор источника")
    available: bool = Field(description="Есть ли покрытие продукта для территории")
    bbox: list[float] = _bbox_field()


class CoverageResponse(BaseModel):
    """Ответ ``GET /coverage``."""

    model_config = ConfigDict(extra="forbid")

    requested_bbox: list[float] = _bbox_field()
    effective_bbox: list[float] = _bbox_field()
    clipped: bool = Field(description="Территория обрезана до покрытия источников")
    products: list[CoverageProduct] = Field(
        description="Доступность продуктов в порядке реестра"
    )
    warnings: list[str] = Field(
        default_factory=list,
        description="Предупреждения по-русски (обрезка, недоступные источники)",
    )


__all__ = ["CoverageProduct", "CoverageRequest", "CoverageResponse"]

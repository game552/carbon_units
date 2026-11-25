"""Ручки покрытия источников: ``GET /coverage`` (bbox) и ``POST /coverage``.

Работают полностью офлайн: используют только реестр
:mod:`app.core.coverage`, без сети и без ``app/data``. ``POST /coverage``
принимает реальную геометрию (``Polygon``/``MultiPolygon``), поэтому выбор
тайлов идёт по каждой части отдельно; ``GET`` оставлен для прямоугольника.
"""

from __future__ import annotations

import math

from fastapi import APIRouter, HTTPException, Query
from shapely.errors import ShapelyError
from shapely.geometry import box

from app.api.schemas.coverage import (
    CoverageProduct,
    CoverageRequest,
    CoverageResponse,
)
from app.core.coverage import CoverageResult, coverage_for_polygon

router = APIRouter(tags=["покрытие"])

# Географические пределы EPSG:4326.
_LON_LIMIT = 180.0
_LAT_LIMIT = 90.0

# Минимальный пролёт bbox (градусы): защищает от вырожденных запросов,
# где площадь практически нулевая, но формально ``west < east``.
_MIN_SPAN = 1e-9


def _validate_bbox(west: float, south: float, east: float, north: float) -> None:
    """Проверяет конечность значений, диапазоны bbox и минимальный пролёт."""
    for name, value in (
        ("west", west),
        ("south", south),
        ("east", east),
        ("north", north),
    ):
        if not math.isfinite(value):
            raise HTTPException(
                status_code=422, detail=f"{name} должен быть конечным числом"
            )
    if not (-_LON_LIMIT <= west < east <= _LON_LIMIT):
        raise HTTPException(
            status_code=422,
            detail=(
                "должно выполняться -180 <= west < east <= 180 "
                f"(получено west={west}, east={east})"
            ),
        )
    if not (-_LAT_LIMIT <= south < north <= _LAT_LIMIT):
        raise HTTPException(
            status_code=422,
            detail=(
                "должно выполняться -90 <= south < north <= 90 "
                f"(получено south={south}, north={north})"
            ),
        )
    if (east - west) <= _MIN_SPAN:
        raise HTTPException(
            status_code=422,
            detail=(
                "пролёт bbox по долготе слишком мал: "
                f"east - west = {east - west!r}, требуется > {_MIN_SPAN}"
            ),
        )
    if (north - south) <= _MIN_SPAN:
        raise HTTPException(
            status_code=422,
            detail=(
                "пролёт bbox по широте слишком мал: "
                f"north - south = {north - south!r}, требуется > {_MIN_SPAN}"
            ),
        )


def _to_response(result: CoverageResult) -> CoverageResponse:
    """Приводит результат ядра к схеме ответа (общий для GET и POST)."""
    return CoverageResponse(
        requested_bbox=[float(value) for value in result.requested_bbox],
        effective_bbox=[float(value) for value in result.effective_bbox],
        clipped=result.clipped,
        products=[
            CoverageProduct(
                source_id=product.source_id,
                available=product.available,
                bbox=[float(value) for value in product.bbox],
            )
            for product in result.products
        ],
        warnings=list(result.warnings),
    )


@router.get(
    "/coverage",
    response_model=CoverageResponse,
    summary="Покрытие источников для bbox",
    description=(
        "Проверяет доступность продуктов (CCI, GFC, MODIS) для прямоугольника "
        "в EPSG:4326 и возвращает эффективную обрезанную территорию."
    ),
)
def get_coverage(
    west: float = Query(..., description="Западная долгота, EPSG:4326"),
    south: float = Query(..., description="Южная широта, EPSG:4326"),
    east: float = Query(..., description="Восточная долгота, EPSG:4326"),
    north: float = Query(..., description="Северная широта, EPSG:4326"),
) -> CoverageResponse:
    """Возвращает доступность источников и эффективный bbox."""
    _validate_bbox(west, south, east, north)

    result = coverage_for_polygon(box(west, south, east, north))
    return _to_response(result)


@router.post(
    "/coverage",
    response_model=CoverageResponse,
    summary="Покрытие источников для GeoJSON-геометрии",
    description=(
        "Проверяет доступность продуктов для реальной геометрии "
        "(Polygon/MultiPolygon) в EPSG:4326. Выбор тайлов — по каждой части "
        "мультиполигона отдельно. Некорректная геометрия или нулевая площадь "
        "возвращают 422."
    ),
)
def post_coverage(request: CoverageRequest) -> CoverageResponse:
    """Принимает GeoJSON-геометрию и возвращает покрытие источников."""
    try:
        result = coverage_for_polygon(request.geometry.model_dump())
    except (ValueError, TypeError, KeyError, AttributeError, ShapelyError) as exc:
        raise HTTPException(
            status_code=422, detail=f"некорректная геометрия: {exc}"
        ) from exc
    return _to_response(result)

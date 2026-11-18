"""Маршруты расчёта (срез S2): каркас без расчётного ядра.

``POST /calculate`` пока возвращает заглушку, валидную по контракту
``Report``, и складывает её в in-memory хранилище. Реальные формулы,
геометрия и источники данных подключаются в срезах S4/S5/S9/S10.
"""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, status as http_status

from app.api.deps import get_report, save_report
from app.api.schemas.report import (
    SCHEMA_VERSION,
    AoiStock,
    ChangesFeatureCollection,
    DatesInfo,
    InputInfo,
    ParamsInfo,
    Report,
    ReportStatus,
    SourceInfo,
    StockInfo,
    UncertaintyInfo,
    UnitsInfo,
    YearlyPoint,
    YearlySeries,
)
from app.api.schemas.request import CalculateRequest

router = APIRouter(tags=["расчёт"])

# Текст причины: по нему видно, что это заглушка, а не настоящий расчёт.
STUB_REASON = "расчётное ядро ещё не подключено: ответ сформирован заглушкой (срез S2)"

# Правдоподобные константы заглушки: реальные значения появятся вместе с ядром.
STUB_AREA_HA = 1000.0
STUB_STOCK_TC_HA = 70.0
STUB_SHA256 = "0" * 64


def _stub_sources(computed_on: datetime) -> list[SourceInfo]:
    """Заглушечные источники данных (нужен минимум один по контракту)."""
    return [
        SourceInfo(
            name="ESA CCI Biomass",
            version="заглушка",
            sha256=STUB_SHA256,
            date=computed_on.date(),
        ),
        SourceInfo(
            name="Sentinel-2 L2A",
            version="заглушка",
            sha256=STUB_SHA256,
            date=computed_on.date(),
        ),
    ]


def _build_stub_report(calc_id: UUID, payload: CalculateRequest) -> Report:
    """Собирает отчёт-заглушку, валидный по контракту ``Report``."""
    aoi_ids = payload.aoi_ids or ["AOI_1"]
    total_area_ha = STUB_AREA_HA * len(aoi_ids)
    by_aoi = [
        AoiStock(
            aoi_id=aoi_id,
            current_tc_ha=STUB_STOCK_TC_HA,
            area_ha=STUB_AREA_HA,
            total_tc=STUB_STOCK_TC_HA * STUB_AREA_HA,
        )
        for aoi_id in aoi_ids
    ]
    points = [
        YearlyPoint(
            year=year,
            stock_tc_ha=STUB_STOCK_TC_HA,
            delta_tc_ha=0.0,
            emissions_t_co2e=0.0,
        )
        for year in range(payload.year_start, payload.year_end + 1)
    ]
    computed_at = datetime.now(timezone.utc)

    return Report(
        calc_id=calc_id,
        status=ReportStatus.PARTIAL,
        status_reason=STUB_REASON,
        input=InputInfo(
            aoi_ids=aoi_ids,
            area_ha=total_area_ha,
            year_start=payload.year_start,
            year_end=payload.year_end,
            geometry=payload.geometry,
        ),
        stock=StockInfo(
            current_tc_ha=STUB_STOCK_TC_HA,
            year=min(2024, payload.year_end),
            total_tc=STUB_STOCK_TC_HA * total_area_ha,
            by_aoi=by_aoi,
        ),
        uncertainty=UncertaintyInfo(lower=-1000.0, upper=-500.0),
        units=UnitsInfo(potential_units=0),
        yearly=YearlySeries(
            points=points,
            cumulative_delta_tc_ha=0.0,
            cumulative_emissions_t_co2e=0.0,
        ),
        changes_geojson=ChangesFeatureCollection(),
        sources=_stub_sources(computed_at),
        dates=DatesInfo(
            computed_at=computed_at,
            # Годы методики синхронны с parameters.csv; горизонт — из запроса.
            history_start_year=2015,
            history_end_year=2019,
            scenario_end_year=payload.year_end,
        ),
        params=ParamsInfo(
            c_to_co2=44 / 12,
            unc_threshold=0.10,
            buffer_share=0.15,
            issue_share=0.85,
            price_low=500.0,
            price_base=1500.0,
            price_high=4000.0,
        ),
        schema_version=SCHEMA_VERSION,
    )


@router.post(
    "/calculate",
    response_model=Report,
    summary="Запустить расчёт (заглушка)",
    description="Принимает запрос и возвращает отчёт-заглушку: расчётное ядро ещё не подключено.",
)
def start_calculation(payload: CalculateRequest) -> Report:
    """Создаёт отчёт-заглушку и сохраняет его по новому ``calc_id``."""
    report = _build_stub_report(uuid4(), payload)
    save_report(report)
    return report


@router.get(
    "/calc/{calc_id}",
    response_model=Report,
    summary="Получить отчёт по идентификатору",
)
def read_calculation(calc_id: UUID) -> Report:
    """Возвращает сохранённый отчёт или 404, если ``calc_id`` неизвестен."""
    report = get_report(calc_id)
    if report is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="Отчёт с указанным calc_id не найден",
        )
    return report

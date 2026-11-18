"""Сквозные тесты API расчёта (срез S10): POST /calculate и GET /calc/{id}.

Все проверки идут через FastAPI-приложение и настоящий сервис, но с
in-memory SQLite: боевая БД не создаётся. Данные берутся из ``app/data``,
поэтому тесты помечены ``requires_data``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterator
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_session
from app.api.main import app
from app.api.schemas.report import Report, ReportStatus, report_json_schema
from app.db.base import Base
from conftest import requires_data
from test_contract import validate_json

AOI_IDS = ("RU_TVER_01", "RU_VOLOGDA_02", "RU_MORDOVIA_03", "RU_MORDOVIA_04")

OUTSIDE_GEOMETRY = {
    "type": "Polygon",
    "coordinates": [[[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0], [0.0, 0.0]]],
}


def _aoi_geometry(data_dir: Path, aoi_id: str) -> dict[str, Any]:
    """Геометрия AOI из ``areas.geojson``."""
    payload = json.loads((data_dir / "areas.geojson").read_text(encoding="utf-8"))
    for feature in payload["features"]:
        if feature.get("properties", {}).get("aoi_id") == aoi_id:
            return feature["geometry"]
    raise AssertionError(f"AOI {aoi_id} отсутствует в areas.geojson")


@pytest.fixture()
def client() -> Iterator[TestClient]:
    """Клиент API с подменённой сессией на in-memory SQLite."""
    engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    def override_session() -> Iterator[Session]:
        session = factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    app.dependency_overrides[get_session] = override_session
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.pop(get_session, None)
        engine.dispose()


def _payload(
    geometry: dict[str, Any],
    year_start: int,
    year_end: int,
    aoi_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Тело запроса на расчёт."""
    payload: dict[str, Any] = {
        "geometry": geometry,
        "year_start": year_start,
        "year_end": year_end,
    }
    if aoi_ids is not None:
        payload["aoi_ids"] = aoi_ids
    return payload


@requires_data
@pytest.mark.parametrize("aoi_id", AOI_IDS)
def test_calculate_observed_period_ok(client: TestClient, data_dir: Path, aoi_id: str):
    """E2E по каждому AOI за 2019–2024: ok, запас > 0, ряд 2019–2024, Q — int."""
    payload = _payload(_aoi_geometry(data_dir, aoi_id), 2019, 2024, [aoi_id])
    response = client.post("/calculate", json=payload)
    assert response.status_code == 200, response.text

    body = response.json()
    report = Report.model_validate(body)
    validate_json(body, report_json_schema())

    assert report.status is ReportStatus.OK
    assert report.stock.current_tc_ha is not None and report.stock.current_tc_ha > 0
    assert [point.year for point in report.yearly.points] == list(range(2019, 2025))
    assert isinstance(report.units.potential_units, int)
    assert report.schema_version == "1.1"
    # Геометрия событий не выдумывается: площадь события — в properties.
    assert all(
        feature.geometry is None for feature in report.changes_geojson.features
    )


@requires_data
def test_calculate_forecast_is_partial(client: TestClient, data_dir: Path):
    """2019–2029: partial, причина про экстраполяцию CCI, метка «сценарный»."""
    payload = _payload(_aoi_geometry(data_dir, "RU_TVER_01"), 2019, 2029, ["RU_TVER_01"])
    response = client.post("/calculate", json=payload)
    assert response.status_code == 200, response.text

    report = Report.model_validate(response.json())
    assert report.status is ReportStatus.PARTIAL
    assert report.status_reason
    assert "CCI" in report.status_reason or "2024" in report.status_reason
    assert report.uncertainty.label == "сценарный"
    assert isinstance(report.units.potential_units, int)


@requires_data
def test_calculate_out_of_coverage_has_no_units(client: TestClient, data_dir: Path):
    """2030 вне покрытия таблицы: единицы не считаются, причина информативна."""
    payload = _payload(_aoi_geometry(data_dir, "RU_TVER_01"), 2019, 2030, ["RU_TVER_01"])
    response = client.post("/calculate", json=payload)
    assert response.status_code == 200, response.text

    report = Report.model_validate(response.json())
    assert report.status is ReportStatus.FAILED
    assert report.units.potential_units == 0
    assert report.status_reason
    assert "2030" in report.status_reason


@requires_data
def test_calculate_outside_aoi_fails(client: TestClient):
    """Полигон вне всех AOI: failed, Q=0, ответ валиден и не падает."""
    response = client.post("/calculate", json=_payload(OUTSIDE_GEOMETRY, 2019, 2024))
    assert response.status_code == 200, response.text

    body = response.json()
    report = Report.model_validate(body)
    validate_json(body, report_json_schema())
    assert report.status is ReportStatus.FAILED
    assert report.units.potential_units == 0
    assert "не пересекается" in (report.status_reason or "")
    assert report.stock.current_tc_ha is None
    assert report.yearly.points == []
    assert report.uncertainty.is_scenario is False


@requires_data
def test_calculate_unknown_aoi_has_reason(client: TestClient, data_dir: Path):
    """Неизвестный AOI не теряется молча: failed/partial и причина с именем."""
    payload = _payload(
        _aoi_geometry(data_dir, "RU_TVER_01"), 2019, 2024, ["RU_UNKNOWN_99"]
    )
    response = client.post("/calculate", json=payload)
    assert response.status_code == 200, response.text

    body = response.json()
    report = Report.model_validate(body)
    validate_json(body, report_json_schema())
    assert report.status is ReportStatus.FAILED
    assert "RU_UNKNOWN_99" in (report.status_reason or "")


@requires_data
def test_calculate_zero_duration_has_reason(client: TestClient, data_dir: Path):
    """year_start == year_end: partial, Q=0 и понятная причина."""
    payload = _payload(_aoi_geometry(data_dir, "RU_TVER_01"), 2024, 2024, ["RU_TVER_01"])
    response = client.post("/calculate", json=payload)
    assert response.status_code == 200, response.text

    report = Report.model_validate(response.json())
    assert report.status is ReportStatus.PARTIAL
    assert report.units.potential_units == 0
    assert "длительность" in (report.status_reason or "")


@requires_data
def test_calculate_roundtrip_through_database(client: TestClient, data_dir: Path):
    """POST /calculate → GET /calc/{id} возвращает тот же отчёт."""
    payload = _payload(_aoi_geometry(data_dir, "RU_TVER_01"), 2019, 2024, ["RU_TVER_01"])
    created = client.post("/calculate", json=payload)
    assert created.status_code == 200, created.text
    body = created.json()

    fetched = client.get(f"/calc/{body['calc_id']}")
    assert fetched.status_code == 200
    assert fetched.json() == body


def test_unknown_calc_id_returns_404(client: TestClient):
    """Неизвестный calc_id даёт 404."""
    response = client.get(f"/calc/{uuid4()}")
    assert response.status_code == 404


@requires_data
def test_repeat_request_is_idempotent(client: TestClient, data_dir: Path):
    """Тот же вход возвращает тот же calc_id (идемпотентность по хешу)."""
    payload = _payload(_aoi_geometry(data_dir, "RU_TVER_01"), 2019, 2024, ["RU_TVER_01"])
    first = client.post("/calculate", json=payload).json()
    second = client.post("/calculate", json=payload).json()
    assert first["calc_id"] == second["calc_id"]

"""Базовые тесты API: health, расчёт и строгость валидации запроса.

После среза S10 ``POST /calculate`` вызывает реальный сервис и пишет отчёт
в БД. Тесты работают с in-memory SQLite через подмену зависимости сессии,
поэтому боевая БД не создаётся. Проверки формы ответа не зависят от
наличия ``app/data``: без данных сервис честно возвращает ``failed``.
"""

from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.api.schemas.report import SCHEMA_VERSION, Report, report_json_schema

# Валидатор подмножества JSON Schema живёт в тестах контракта.
from test_contract import validate_json


def test_health(client: TestClient) -> None:
    """/health отвечает 200 и фиксированным статусом."""
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_calculate_returns_valid_report(client: TestClient, valid_payload: dict[str, Any]) -> None:
    """Ответ POST /calculate валиден по модели Report и JSON Schema."""
    response = client.post("/calculate", json=valid_payload)
    assert response.status_code == 200

    body = response.json()
    report = Report.model_validate(body)
    validate_json(body, report_json_schema())

    assert report.input.year_start == 2019
    assert report.input.year_end == 2029
    assert report.input.aoi_ids == ["RU_TVER_01", "RU_VOLOGDA_02"]
    # Контракт 1.2: версия схемы и допустимые статусы.
    assert report.schema_version == SCHEMA_VERSION
    assert report.status.value in {"ok", "partial", "failed"}


def test_calculate_without_aoi_ids(
    client: TestClient,
    valid_payload: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """aoi_ids опционален: отчёт всё равно содержит непустой список AOI.

    Без ``aoi_ids`` «остаток» прямоугольника вне AOI обслуживается сетевым
    конвейером. В тесте сеть выключена: проверяем fallback и валидность
    ответа, а не реальную загрузку (см. ``tests/test_live_download.py``).
    """
    monkeypatch.setenv("DOWNLOAD_ENABLED", "0")
    payload = {key: value for key, value in valid_payload.items() if key != "aoi_ids"}
    response = client.post("/calculate", json=payload)
    assert response.status_code == 200
    report = Report.model_validate(response.json())
    assert report.input.aoi_ids


def test_sync_remote_calculation_requires_async_when_network_enabled(
    client: TestClient,
    valid_payload: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Сетевой расчёт вне AOI через синхронный /calculate отклоняется."""
    from app.api.routes import calculate as calculate_route

    monkeypatch.setenv("DOWNLOAD_ENABLED", "1")
    monkeypatch.setattr(
        calculate_route,
        "_remote_network_check",
        lambda payload, session: (True, None, None, None),
    )
    payload = {key: value for key, value in valid_payload.items() if key != "aoi_ids"}
    response = client.post("/calculate", json=payload)
    assert response.status_code == 422
    assert "async" in response.json()["detail"]


def test_needs_remote_network_checks_leftover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sync-отказ только когда вне AOI реально остаётся сетевой остаток."""
    from types import SimpleNamespace

    from shapely.geometry import box

    from app.api.routes import calculate as calculate_route
    from app.api.schemas.request import CalculateRequest

    def make_payload(geometry: dict[str, Any], aoi_ids=None) -> CalculateRequest:
        return CalculateRequest(
            geometry=geometry,
            year_start=2019,
            year_end=2024,
            aoi_ids=aoi_ids,
        )

    inside = {
        "type": "Polygon",
        "coordinates": [[[1, 1], [2, 1], [2, 2], [1, 2], [1, 1]]],
    }
    outside = {
        "type": "Polygon",
        "coordinates": [[[20, 20], [21, 20], [21, 21], [20, 21], [20, 20]]],
    }
    reference = SimpleNamespace(aoi_geometries={"A": box(0, 0, 10, 10)})
    monkeypatch.setattr(
        calculate_route.ReferenceData,
        "from_db",
        staticmethod(lambda session, data_dir=None: reference),
    )
    monkeypatch.setenv("DOWNLOAD_ENABLED", "1")

    assert calculate_route._needs_remote_network(make_payload(inside), None) is False
    assert calculate_route._needs_remote_network(make_payload(outside), None) is True
    assert (
        calculate_route._needs_remote_network(
            make_payload(outside, ["A"]), None
        )
        is False
    )
    needs, ref, query, leftovers = calculate_route._remote_network_check(
        make_payload(outside), None
    )
    assert needs is True
    assert ref is reference
    assert query is not None
    assert leftovers
    monkeypatch.setenv("DOWNLOAD_ENABLED", "0")
    assert calculate_route._needs_remote_network(make_payload(outside), None) is False


def test_sync_calculation_concurrency_limit(
    client: TestClient,
    valid_payload: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """При исчерпании слотов синхронный /calculate возвращает 429."""
    from app.api.routes import calculate as calculate_route

    monkeypatch.setenv("MAX_CONCURRENT_SYNC_CALCULATIONS", "1")
    monkeypatch.setattr(calculate_route, "_SYNC_ACTIVE", 0)
    assert calculate_route._try_acquire_sync_slot() is True
    try:
        response = client.post("/calculate", json=valid_payload)
        assert response.status_code == 429
        assert "Retry-After" in response.headers
    finally:
        calculate_route._release_sync_slot()


def test_calc_id_is_persisted(client: TestClient, valid_payload: dict[str, Any]) -> None:
    """GET /calc/{calc_id} возвращает сохранённый отчёт по calc_id."""
    created = client.post("/calculate", json=valid_payload).json()
    calc_id = created["calc_id"]
    assert calc_id

    response = client.get(f"/calc/{calc_id}")
    assert response.status_code == 200
    assert response.json() == created


def test_calc_conflict_returns_409(
    client: TestClient, valid_payload: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Конфликт сохранения расчёта отдаётся кодом 409, а не 500."""
    from app.api.routes import calculate as calculate_route
    from app.db import repository

    def conflict(*args: Any, **kwargs: Any) -> None:
        raise repository.CalcConflict("calc_id занят")

    monkeypatch.setattr(calculate_route, "calculate_and_save", conflict)

    response = client.post("/calculate", json=valid_payload)

    assert response.status_code == 409
    assert "calc_id" in response.json()["detail"]


def test_unknown_calc_id_returns_404(client: TestClient) -> None:
    """Неизвестный calc_id даёт 404."""
    response = client.get(f"/calc/{uuid4()}")
    assert response.status_code == 404


@pytest.mark.parametrize(
    "mutator",
    [
        pytest.param(lambda p: p.pop("geometry"), id="без-geometry"),
        pytest.param(lambda p: p.update(year_end=2018), id="year_end-меньше-year_start"),
        pytest.param(lambda p: p.update(year_start=2024, year_end=2024), id="нулевой-период"),
        pytest.param(lambda p: p.update(geometry={"type": "Point", "coordinates": [0, 0]}),
                     id="неверный-тип-геометрии"),
        pytest.param(lambda p: p.update(year_start=2019, year_end=2050, extra=1), id="лишнее-поле"),
    ],
)
def test_invalid_payload_returns_422(
    client: TestClient, valid_payload: dict[str, Any], mutator: Any
) -> None:
    """Невалидное тело запроса отвергается кодом 422."""
    payload = json.loads(json.dumps(valid_payload))
    mutator(payload)
    response = client.post("/calculate", json=payload)
    assert response.status_code == 422


def test_request_rejects_too_many_vertices() -> None:
    """Огромная геометрия отвергается до расчёта (защита синхронного API)."""
    from app.api.schemas.request import MAX_GEOMETRY_POINTS, CalculateRequest

    ring = [[0.0, 0.0]] * (MAX_GEOMETRY_POINTS + 1)
    with pytest.raises(ValueError, match="лимит"):
        CalculateRequest(
            geometry={"type": "Polygon", "coordinates": [ring]},
            year_start=2019,
            year_end=2020,
        )


def test_openapi_is_available(client: TestClient) -> None:
    """Схема OpenAPI доступна и содержит маршруты расчёта."""
    response = client.get("/openapi.json")
    assert response.status_code == 200

    spec = response.json()
    assert spec["info"]["title"]
    assert "/health" in spec["paths"]
    assert "/calculate" in spec["paths"]
    assert "/calc/{calc_id}" in spec["paths"]

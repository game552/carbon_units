"""Тесты каркаса API (срез S2): health, заглушка расчёта, OpenAPI.

Реальный расчёт здесь не проверяется — по плану среза ядро подключается
позже. Тесты фиксируют форму ответа и строгость валидации запроса.
"""

from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.api.deps import clear_reports
from app.api.main import app
from app.api.schemas.report import Report, report_json_schema

# Валидатор подмножества JSON Schema живёт в тестах контракта,
# чтобы не дублировать его и не требовать пакета ``jsonschema``.
from test_contract import validate_json


@pytest.fixture()
def client() -> TestClient:
    """Клиент с чистым in-memory хранилищем отчётов."""
    clear_reports()
    return TestClient(app)


@pytest.fixture()
def valid_payload() -> dict[str, Any]:
    """Корректное тело запроса на расчёт."""
    return {
        "geometry": {
            "type": "Polygon",
            "coordinates": [
                [[30.0, 56.0], [40.0, 56.0], [40.0, 60.0], [30.0, 60.0], [30.0, 56.0]]
            ],
        },
        "year_start": 2019,
        "year_end": 2029,
        "aoi_ids": ["RU_TVER_01", "RU_VOLOGDA_02"],
    }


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

    assert report.status.value == "partial"
    assert "расчётное ядро ещё не подключено" in (report.status_reason or "")
    assert report.input.year_start == 2019
    assert report.input.year_end == 2029
    assert report.input.aoi_ids == ["RU_TVER_01", "RU_VOLOGDA_02"]


def test_calculate_without_aoi_ids(client: TestClient, valid_payload: dict[str, Any]) -> None:
    """aoi_ids опционален: заглушка подставляет идентификатор по умолчанию."""
    payload = {key: value for key, value in valid_payload.items() if key != "aoi_ids"}
    response = client.post("/calculate", json=payload)
    assert response.status_code == 200
    report = Report.model_validate(response.json())
    assert report.input.aoi_ids


def test_calc_id_is_persisted(client: TestClient, valid_payload: dict[str, Any]) -> None:
    """GET /calc/{calc_id} возвращает сохранённый отчёт по calc_id."""
    created = client.post("/calculate", json=valid_payload).json()
    calc_id = created["calc_id"]
    assert calc_id

    response = client.get(f"/calc/{calc_id}")
    assert response.status_code == 200
    assert response.json() == created


def test_unknown_calc_id_returns_404(client: TestClient) -> None:
    """Неизвестный calc_id даёт 404."""
    response = client.get(f"/calc/{uuid4()}")
    assert response.status_code == 404


@pytest.mark.parametrize(
    "mutator",
    [
        pytest.param(lambda p: p.pop("geometry"), id="без-geometry"),
        pytest.param(lambda p: p.update(year_end=2018), id="year_end-меньше-year_start"),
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


def test_openapi_is_available(client: TestClient) -> None:
    """Схема OpenAPI доступна и содержит все маршруты каркаса."""
    response = client.get("/openapi.json")
    assert response.status_code == 200

    spec = response.json()
    assert spec["info"]["title"]
    assert "/health" in spec["paths"]
    assert "/calculate" in spec["paths"]
    assert "/calc/{calc_id}" in spec["paths"]

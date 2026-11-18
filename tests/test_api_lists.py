"""Тесты новых ручек фронта: GET /calcs и GET /aoi."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.api.routes import history as history_route
from app.service.aoi_service import list_aois

# Фикстуры клиента и валидного запроса переиспользуем из базовых тестов API.
from test_api_stub import client, valid_payload  # noqa: F401


def test_calcs_empty(client: TestClient) -> None:
    """/calcs на пустой БД отдаёт пустую страницу."""
    response = client.get("/calcs")
    assert response.status_code == 200
    assert response.json() == {"items": [], "total": 0, "limit": 50, "offset": 0}


def test_calcs_after_calculate(
    client: TestClient, valid_payload: dict[str, Any]
) -> None:
    """/calcs возвращает сохранённый расчёт и его сводку."""
    created = client.post("/calculate", json=valid_payload).json()

    body = client.get("/calcs").json()
    assert body["total"] == 1
    assert len(body["items"]) == 1

    item = body["items"][0]
    assert item["calc_id"] == created["calc_id"]
    assert item["status"] == created["status"]
    assert item["potential_units"] == created["units"]["potential_units"]
    assert item["area_ha"] == created["input"]["area_ha"]
    assert item["aoi_ids"] == created["input"]["aoi_ids"]
    assert item["year_start"] == 2019
    assert item["year_end"] == 2029
    assert item["created_at"]


def test_calcs_filter_and_pagination(
    client: TestClient, valid_payload: dict[str, Any]
) -> None:
    """Фильтр по статусу и пагинация работают на реальных записях."""
    first = dict(valid_payload)
    second = dict(valid_payload, year_end=2028)
    client.post("/calculate", json=first)
    client.post("/calculate", json=second)

    failed = client.get("/calcs?status=failed").json()
    assert failed["total"] == 2

    ok = client.get("/calcs?status=ok").json()
    assert ok["total"] == 0

    page = client.get("/calcs?limit=1&offset=1").json()
    assert page["total"] == 2
    assert len(page["items"]) == 1
    assert page["limit"] == 1
    assert page["offset"] == 1


def test_calcs_rejects_invalid_status(client: TestClient) -> None:
    """Недопустимый статус отвергается валидацией FastAPI."""
    assert client.get("/calcs?status=unknown").status_code == 422
    assert client.get("/calcs?limit=500").status_code == 422


def test_aoi_route_returns_items(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """/aoi отдаёт справочник из сервиса в формате схемы."""
    monkeypatch.setattr(
        history_route,
        "list_aois",
        lambda: [{"aoi_id": "RU_TEST_01", "area_ha": 12.5}],
    )
    response = client.get("/aoi")
    assert response.status_code == 200
    assert response.json() == {
        "items": [{"aoi_id": "RU_TEST_01", "area_ha": 12.5, "geometry": None}]
    }


def test_aoi_route_empty_when_no_data(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Без areas.geojson справочник пустой, а не 500."""
    monkeypatch.setattr(history_route, "list_aois", lambda: [])
    response = client.get("/aoi")
    assert response.status_code == 200
    assert response.json() == {"items": []}


def _write_areas(path: Path) -> None:
    payload = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {"aoi_id": "RU_TEST_01"},
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [
                        [[37.0, 55.0], [37.1, 55.0], [37.1, 55.1], [37.0, 55.1], [37.0, 55.0]]
                    ],
                },
            }
        ],
    }
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_list_aois_reads_geojson(tmp_path: Path) -> None:
    """Сервис читает areas.geojson и считает площадь участка."""
    _write_areas(tmp_path / "areas.geojson")
    items = list_aois(data_dir=tmp_path)
    assert len(items) == 1
    assert items[0]["aoi_id"] == "RU_TEST_01"
    assert items[0]["area_ha"] > 0
    assert items[0]["geometry"]["type"] == "Polygon"


def test_list_aois_without_file(tmp_path: Path) -> None:
    """Отсутствие файла — пустой справочник без исключения."""
    assert list_aois(data_dir=tmp_path) == []


def test_openapi_contains_new_routes(client: TestClient) -> None:
    """Новые ручки видны в OpenAPI."""
    spec = client.get("/openapi.json").json()
    assert "/calcs" in spec["paths"]
    assert "/aoi" in spec["paths"]

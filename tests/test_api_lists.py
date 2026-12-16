"""Тесты новых ручек фронта: GET /calcs и GET /aoi."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update
from sqlalchemy.orm import sessionmaker

from app.api.routes import history as history_route
from app.db import models, repository
from app.service.aoi_service import list_aois
from conftest import client_session_hash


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


def _seeded_report(status: str, year_end: int) -> dict[str, Any]:
    """Минимальный отчёт для наполнения БД в обход ``POST /calculate``.

    Поля ``input``/``params``/``schema_version`` нужны для хеша входа, а
    ``units.potential_units`` и ``input.area_ha`` — для сводки ``/calcs``.
    Разные года окончания дают разные хеши, то есть разные записи.
    """
    return {
        "schema_version": "1.2",
        "input": {
            "geometry": {
                "type": "Polygon",
                "coordinates": [
                    [[30.0, 56.0], [40.0, 56.0], [40.0, 60.0], [30.0, 60.0], [30.0, 56.0]]
                ],
            },
            "year_start": 2019,
            "year_end": year_end,
            "aoi_ids": ["RU_TVER_01"],
            "area_ha": 1000.0 + year_end,
        },
        "params": {"cf_agb": 0.5},
        "status": status,
        "status_reason": None if status == "ok" else "причина для теста",
        "units": {"potential_units": 10 + year_end},
    }


def test_calcs_filter_and_pagination(
    client: TestClient, session_factory: sessionmaker
) -> None:
    """Фильтр по статусу и пагинация не зависят от результата ``/calculate``.

    Записи создаются напрямую в БД, поэтому тест детерминирован и проходит
    как с ``app/data``, так и без неё.
    """
    seeded = [
        _seeded_report("ok", 2024),
        _seeded_report("partial", 2025),
        _seeded_report("failed", 2026),
    ]
    session_hash = client_session_hash(client)
    with session_factory() as session:
        for report in seeded:
            repository.save_calc(
                report, session=session, session_hash=session_hash
            )
        session.commit()

    for status in ("ok", "partial", "failed"):
        body = client.get(f"/calcs?status={status}").json()
        assert body["total"] == 1
        assert [item["status"] for item in body["items"]] == [status]

    failed = client.get("/calcs?status=failed").json()
    assert failed["items"][0]["status_reason"] == "причина для теста"

    page = client.get("/calcs?limit=2&offset=1").json()
    assert page["total"] == 3
    assert len(page["items"]) == 2
    assert page["limit"] == 2
    assert page["offset"] == 1

    last = client.get("/calcs?limit=1&offset=2").json()
    assert last["total"] == 3
    assert len(last["items"]) == 1


def test_calcs_tolerates_non_object_report_json(
    client: TestClient, session_factory: sessionmaker
) -> None:
    """Валидный JSON-не-объект в снапшоте не роняет ``GET /calcs``."""
    session_hash = client_session_hash(client)
    with session_factory() as session:
        calc_id = repository.save_calc(
            _seeded_report("ok", 2024),
            session=session,
            session_hash=session_hash,
        )
        # Дочерних строк нет, поэтому карточка возьмёт снапшот.
        session.execute(
            models.CalcInputAoi.__table__.delete().where(
                models.CalcInputAoi.calc_id == calc_id
            )
        )
        session.execute(
            models.CalcUnits.__table__.delete().where(
                models.CalcUnits.calc_id == calc_id
            )
        )
        session.execute(
            update(models.Calc)
            .where(models.Calc.calc_id == calc_id)
            .values(report_json="[1]")
        )
        session.commit()

    response = client.get("/calcs")

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    assert body["items"][0]["aoi_ids"] == []
    assert body["items"][0]["potential_units"] == 0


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
        lambda **kwargs: [{"aoi_id": "RU_TEST_01", "area_ha": 12.5}],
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
    monkeypatch.setattr(history_route, "list_aois", lambda **kwargs: [])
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

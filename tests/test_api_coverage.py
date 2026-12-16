"""Тесты ``GET /coverage``: контракт ответа и валидация bbox (E1)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.api.main import app


@pytest.fixture()
def client():
    """Клиент API; авто-сидинг отключён в conftest, БД не нужна."""
    with TestClient(app) as test_client:
        yield test_client


def test_coverage_inside_region(client: TestClient):
    """Полностью покрытый bbox: без обрезки и предупреждений."""
    response = client.get(
        "/coverage",
        params={"west": 32.9, "south": 56.59, "east": 32.98, "north": 56.63},
    )
    assert response.status_code == 200
    body = response.json()

    assert body["requested_bbox"] == pytest.approx([32.9, 56.59, 32.98, 56.63])
    assert body["effective_bbox"] == pytest.approx([32.9, 56.59, 32.98, 56.63])
    assert body["clipped"] is False
    assert body["warnings"] == []
    assert [item["source_id"] for item in body["products"]] == [
        "CCI_V7",
        "GFC_2025_V113",
        "MODIS_MCD64A1_061",
    ]
    assert all(item["available"] for item in body["products"])
    for item in body["products"]:
        assert len(item["bbox"]) == 4


def test_coverage_partial_returns_clipped(client: TestClient):
    """Запрос севернее footprint: effective — пересечение, warning об обрезке."""
    response = client.get(
        "/coverage",
        params={"west": 28.0, "south": 20.0, "east": 35.0, "north": 90.0},
    )
    assert response.status_code == 200
    body = response.json()

    assert body["clipped"] is True
    assert body["effective_bbox"] == pytest.approx([28.0, 20.0, 35.0, 80.0])
    assert body["warnings"][0].startswith(
        "территория обрезана до покрытия источников:"
    )
    availability = {item["source_id"]: item["available"] for item in body["products"]}
    assert availability["CCI_V7"] is True
    assert availability["GFC_2025_V113"] is False
    assert availability["MODIS_MCD64A1_061"] is True
    # «CCI недоступен» не дублируется вместе с предупреждением об обрезке.
    assert not any("CCI_V7 недоступен" in warning for warning in body["warnings"])


def test_coverage_rejects_too_many_vertices(client: TestClient):
    """POST /coverage отвергает огромную геометрию до тяжёлых shapely-операций."""
    from app.api.schemas.report import MAX_GEOMETRY_POINTS

    ring = [[0.0, 0.0]] * (MAX_GEOMETRY_POINTS + 1)
    response = client.post(
        "/coverage",
        json={"geometry": {"type": "Polygon", "coordinates": [ring]}},
    )
    assert response.status_code == 422
    assert "лимит" in response.text


def test_coverage_outside_region(client: TestClient):
    """Полюс выше 80°: пустой effective bbox, CCI/GFC недоступны, MODIS — да."""
    response = client.get(
        "/coverage",
        params={"west": 0.0, "south": 85.0, "east": 10.0, "north": 90.0},
    )
    assert response.status_code == 200
    body = response.json()

    assert body["clipped"] is True
    assert body["effective_bbox"] == [0.0, 0.0, 0.0, 0.0]
    availability = {item["source_id"]: item["available"] for item in body["products"]}
    assert availability["CCI_V7"] is False
    assert availability["GFC_2025_V113"] is False
    assert availability["MODIS_MCD64A1_061"] is True
    assert any("недоступен" in warning for warning in body["warnings"])
    assert not any("CCI_V7 недоступен" in warning for warning in body["warnings"])


def test_coverage_canary_28n_is_covered(client: TestClient):
    """Канары (28° с.ш.) полностью покрыты глобальной сеткой."""
    response = client.get(
        "/coverage",
        params={"west": -16.0, "south": 27.5, "east": -15.0, "north": 28.5},
    )
    assert response.status_code == 200
    body = response.json()

    assert body["clipped"] is False
    assert body["warnings"] == []
    assert all(item["available"] for item in body["products"])


def test_coverage_ocean_point_is_available(client: TestClient):
    """Океан внутри footprint: доступно, без 500 и без сети."""
    response = client.get(
        "/coverage",
        params={"west": -140.0, "south": 0.0, "east": -139.0, "north": 1.0},
    )
    assert response.status_code == 200
    body = response.json()

    assert body["clipped"] is False
    assert body["warnings"] == []
    assert all(item["available"] for item in body["products"])


def test_coverage_world_bbox_clips_to_cci_footprint(client: TestClient):
    """Мировой bbox: effective — CCI footprint, без 500 и дубля CCI-warning."""
    response = client.get(
        "/coverage",
        params={"west": -180.0, "south": -90.0, "east": 180.0, "north": 90.0},
    )
    assert response.status_code == 200
    body = response.json()

    assert body["clipped"] is True
    assert body["effective_bbox"] == pytest.approx([-180.0, -80.0, 180.0, 80.0])
    availability = {item["source_id"]: item["available"] for item in body["products"]}
    assert availability["CCI_V7"] is True
    assert availability["GFC_2025_V113"] is False
    assert availability["MODIS_MCD64A1_061"] is True
    assert not any("CCI_V7 недоступен" in warning for warning in body["warnings"])


@pytest.mark.parametrize(
    "params",
    [
        {"west": 35.0, "south": 55.0, "east": 35.0, "north": 60.0},
        {"west": 36.0, "south": 55.0, "east": 35.0, "north": 60.0},
        {"west": 30.0, "south": 60.0, "east": 35.0, "north": 60.0},
        {"west": 30.0, "south": 61.0, "east": 35.0, "north": 60.0},
    ],
)
def test_coverage_invalid_bbox_is_422(client: TestClient, params: dict):
    """Нарушение ``west < east``/``south < north`` — 422."""
    response = client.get("/coverage", params=params)
    assert response.status_code == 422


def test_coverage_missing_or_bad_params_is_422(client: TestClient):
    """Отсутствие параметра или нечисловое значение — 422."""
    assert client.get("/coverage").status_code == 422
    assert (
        client.get(
            "/coverage",
            params={"west": "abc", "south": 55.0, "east": 35.0, "north": 60.0},
        ).status_code
        == 422
    )


@pytest.mark.parametrize(
    "params",
    [
        # Не конечные значения (nan/inf/-inf) не должны проходить сравнения.
        {"west": "nan", "south": 55.0, "east": 35.0, "north": 60.0},
        {"west": 30.0, "south": "inf", "east": 35.0, "north": 60.0},
        {"west": 30.0, "south": 55.0, "east": "-inf", "north": 60.0},
        {"west": 30.0, "south": 55.0, "east": 35.0, "north": "inf"},
        # Широта за пределами ±90°.
        {"west": 30.0, "south": 91.0, "east": 35.0, "north": 92.0},
        {"west": 30.0, "south": -92.0, "east": 35.0, "north": -91.0},
        # Долгота за пределами ±180°.
        {"west": -181.0, "south": 55.0, "east": 35.0, "north": 60.0},
        {"west": 30.0, "south": 55.0, "east": 181.0, "north": 60.0},
    ],
)
def test_coverage_non_finite_or_out_of_range_bbox_is_422(
    client: TestClient, params: dict
):
    """nan/inf/±91° и выход за ±180° — 422 с понятным detail."""
    response = client.get("/coverage", params=params)
    assert response.status_code == 422
    assert response.json()["detail"]


def test_coverage_multi_tile_no_clip_no_seam(client: TestClient):
    """Запрос через стык 40° в.д.: multi-tile покрывает целиком, стыка нет."""
    response = client.get(
        "/coverage",
        params={"west": 35.0, "south": 55.0, "east": 45.0, "north": 60.0},
    )
    assert response.status_code == 200
    body = response.json()

    assert body["clipped"] is False
    assert body["effective_bbox"] == pytest.approx([35.0, 55.0, 45.0, 60.0])
    assert not any("стык" in warning for warning in body["warnings"])
    assert all(item["available"] for item in body["products"])


def test_coverage_tiny_bbox_is_422(client: TestClient):
    """Крошечный пролёт bbox (east - west = 1e-320) — 422, не 500."""
    response = client.get(
        "/coverage",
        params={"west": 0.0, "south": 55.0, "east": 1e-320, "north": 60.0},
    )
    assert response.status_code == 422
    assert response.json()["detail"]


def test_post_coverage_multipolygon_tver_vologda(client: TestClient):
    """POST MultiPolygon(Tver+Vologda): per-part выбор, без обрезки и стыка."""
    payload = {
        "geometry": {
            "type": "MultiPolygon",
            "coordinates": [
                [
                    [
                        [32.91, 56.59],
                        [32.974, 56.59],
                        [32.974, 56.63],
                        [32.91, 56.63],
                        [32.91, 56.59],
                    ]
                ],
                [
                    [
                        [40.66975, 59.43],
                        [40.73375, 59.43],
                        [40.73375, 59.47],
                        [40.66975, 59.47],
                        [40.66975, 59.43],
                    ]
                ],
            ],
        }
    }
    response = client.post("/coverage", json=payload)
    assert response.status_code == 200
    body = response.json()

    assert body["clipped"] is False
    assert not any("стык" in warning for warning in body["warnings"])
    assert body["requested_bbox"] == pytest.approx(
        [32.91, 56.59, 40.73375, 59.47]
    )
    assert body["effective_bbox"] == pytest.approx(
        [32.91, 56.59, 40.73375, 59.47]
    )
    assert all(item["available"] for item in body["products"])


@pytest.mark.parametrize(
    "geometry",
    [
        # Пустой полигон без площади.
        {"type": "Polygon", "coordinates": []},
        # Вырожденный полигон с нулевой площадью.
        {"type": "Polygon", "coordinates": [[[40.0, 55.0], [41.0, 56.0], [40.0, 55.0]]]},
        # Битая структура координат.
        {"type": "Polygon", "coordinates": "not-a-list"},
    ],
)
def test_post_coverage_broken_geometry_is_422(client: TestClient, geometry: dict):
    """Битая/пустая геометрия даёт 422, а не 500."""
    response = client.post("/coverage", json={"geometry": geometry})
    assert response.status_code == 422
    assert response.json()["detail"]

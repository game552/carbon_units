"""Тесты SQL-аналитики по нормализованным таблицам (E5).

Все тесты работают с in-memory SQLite: боевая БД ``var/app.db`` не создаётся.
Отчёты сохраняются через ``repository.save_calc`` на основе фикстуры
``tests/fixtures/sample_report.json`` с заменой полей.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.api.schemas.analytics import (
    AoiStatsResponse,
    ChangesStatsResponse,
    SummaryResponse,
    YearlyStat,
)
from app.db import repository
from app.db.session import reset_default_engine
from conftest import client_session_hash

REPO_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_REPORT = Path(__file__).resolve().parent / "fixtures" / "sample_report.json"

# Боевые файлы БД: тесты не должны их создавать.
PROD_DB_PATHS = (REPO_ROOT / "var" / "app.db", REPO_ROOT / "app" / "data" / "app.db")


@pytest.fixture(autouse=True)
def _isolate_default_engine(monkeypatch):
    """Guard: тесты не создают и не трогают боевую БД."""
    existed = {path: path.exists() for path in PROD_DB_PATHS}
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    reset_default_engine()
    try:
        yield
    finally:
        reset_default_engine()
        assert {path: path.exists() for path in PROD_DB_PATHS} == existed


def _sample() -> dict[str, Any]:
    """Копия образца отчёта контракта 1.2."""
    return json.loads(SAMPLE_REPORT.read_text(encoding="utf-8"))


def _make_report(
    *,
    calc_id: str,
    status: str,
    aoi_ids: list[str],
    area_ha: float,
    potential_units: int | None,
    stock: dict[str, Any] | None,
    yearly: list[dict[str, Any]],
    changes: list[dict[str, Any]],
    marker: str,
) -> dict[str, Any]:
    """Отчёт на основе образца с заменой полей, влияющих на аналитику."""
    report = _sample()
    report["calc_id"] = calc_id
    report["status"] = status
    report["status_reason"] = None if status == "ok" else "причина для теста"
    report["input"]["aoi_ids"] = list(aoi_ids)
    report["input"]["area_ha"] = area_ha
    # Уникальный маркер меняет хеш входа: отчёты не перекрывают друг друга.
    report["params"]["case"] = marker
    report["stock"] = stock
    if potential_units is None:
        report["units"] = None
    else:
        report["units"] = {**report["units"], "potential_units": potential_units}
    report["yearly"] = {
        "points": yearly,
        "cumulative_delta_tc_ha": 0.0,
        "cumulative_emissions_t_co2e": 0.0,
    }
    report["changes_geojson"] = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": None,
                "properties": {
                    "area_ha": change["area_ha"],
                    "date_min": "2019-07-27",
                    "date_max": "2022-08-25",
                    "delta_c_tc": change["delta_c_tc"],
                    "share_of_total": change["share_of_total"],
                    "cause_status": change["cause_status"],
                    "evidence": [],
                },
            }
            for change in changes
        ],
    }
    return report


def _stock(
    current_tc_ha: float,
    total_tc: float,
    by_aoi: list[dict[str, Any]],
) -> dict[str, Any]:
    """Блок ``stock`` отчёта с разбивкой по AOI."""
    return {
        "current_tc_ha": current_tc_ha,
        "year": 2024,
        "pool": "AGB",
        "total_tc": total_tc,
        "by_aoi": by_aoi,
        "suitable_area_ha": sum(item["area_ha"] for item in by_aoi),
        "suitable_data_share": 1.0,
    }


def _seed_reports(session_factory: sessionmaker, session_hash: str) -> None:
    """Сохраняет 4 отчёта сессии: ok, multi-AOI ok, partial и failed."""
    reports = [
        _make_report(
            calc_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            status="ok",
            aoi_ids=["RU_TVER_01"],
            area_ha=1000.0,
            potential_units=100,
            stock=_stock(
                current_tc_ha=100.0,
                total_tc=100000.0,
                by_aoi=[
                    {
                        "aoi_id": "RU_TVER_01",
                        "current_tc_ha": 100.0,
                        "area_ha": 1000.0,
                        "total_tc": 100000.0,
                    }
                ],
            ),
            yearly=[
                {
                    "year": 2019,
                    "stock_tc_ha": 100.0,
                    "delta_tc_ha": 0.0,
                    "emissions_t_co2e": 0.0,
                },
                {
                    "year": 2020,
                    "stock_tc_ha": 110.0,
                    "delta_tc_ha": 10.0,
                    "emissions_t_co2e": -36.666,
                },
                {
                    "year": 2021,
                    "stock_tc_ha": 120.0,
                    "delta_tc_ha": 10.0,
                    "emissions_t_co2e": -36.666,
                },
            ],
            changes=[
                {
                    "cause_status": "deforestation",
                    "area_ha": 10.0,
                    "delta_c_tc": -5.0,
                    "share_of_total": 0.5,
                }
            ],
            marker="A",
        ),
        _make_report(
            calc_id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
            status="ok",
            aoi_ids=["RU_VOLOGDA_02", "RU_TVER_01"],
            area_ha=3000.0,
            potential_units=300,
            stock=_stock(
                current_tc_ha=166.66666666666666,
                total_tc=500000.0,
                by_aoi=[
                    {
                        "aoi_id": "RU_VOLOGDA_02",
                        "current_tc_ha": 200.0,
                        "area_ha": 2000.0,
                        "total_tc": 400000.0,
                    },
                    {
                        "aoi_id": "RU_TVER_01",
                        "current_tc_ha": 100.0,
                        "area_ha": 1000.0,
                        "total_tc": 100000.0,
                    },
                ],
            ),
            yearly=[
                {
                    "year": 2019,
                    "stock_tc_ha": 200.0,
                    "delta_tc_ha": 0.0,
                    "emissions_t_co2e": 0.0,
                },
                {
                    "year": 2020,
                    "stock_tc_ha": 210.0,
                    "delta_tc_ha": 10.0,
                    "emissions_t_co2e": -36.666,
                },
                {
                    "year": 2021,
                    "stock_tc_ha": 220.0,
                    "delta_tc_ha": 10.0,
                    "emissions_t_co2e": -36.666,
                },
            ],
            changes=[
                {
                    "cause_status": "deforestation",
                    "area_ha": 20.0,
                    "delta_c_tc": -8.0,
                    "share_of_total": 0.6,
                },
                {
                    "cause_status": "fire",
                    "area_ha": 5.0,
                    "delta_c_tc": -2.0,
                    "share_of_total": 0.2,
                },
            ],
            marker="B",
        ),
        _make_report(
            calc_id="cccccccc-cccc-4ccc-8ccc-cccccccccccc",
            status="partial",
            aoi_ids=["RU_MORDOVIA_03"],
            area_ha=500.0,
            potential_units=50,
            stock=_stock(
                current_tc_ha=50.0,
                total_tc=25000.0,
                by_aoi=[
                    {
                        "aoi_id": "RU_MORDOVIA_03",
                        "current_tc_ha": 50.0,
                        "area_ha": 500.0,
                        "total_tc": 25000.0,
                    }
                ],
            ),
            yearly=[
                {
                    "year": 2020,
                    "stock_tc_ha": 50.0,
                    "delta_tc_ha": 0.0,
                    "emissions_t_co2e": 0.0,
                },
                {
                    "year": 2021,
                    "stock_tc_ha": 51.0,
                    "delta_tc_ha": 1.0,
                    "emissions_t_co2e": -3.666,
                },
            ],
            changes=[
                {
                    "cause_status": "fire",
                    "area_ha": 2.0,
                    "delta_c_tc": -1.0,
                    "share_of_total": 0.1,
                }
            ],
            marker="C",
        ),
        _make_report(
            calc_id="dddddddd-dddd-4ddd-8ddd-dddddddddddd",
            status="failed",
            aoi_ids=["UNKNOWN_AOI_99"],
            area_ha=100.0,
            potential_units=None,
            stock=None,
            yearly=[],
            changes=[],
            marker="D",
        ),
    ]
    with session_factory() as session:
        for report in reports:
            repository.save_calc(
                report, session=session, session_hash=session_hash
            )
        session.commit()


# ------------------------------- пустая БД -------------------------------


def test_empty_database_returns_zeros(client: TestClient) -> None:
    """Пустая БД: 200, нули, пустые списки и ``None`` для дат/средних."""
    summary = client.get("/analytics/summary")
    assert summary.status_code == 200
    assert summary.json() == {
        "calcs_total": 0,
        "by_status": {"ok": 0, "partial": 0, "failed": 0},
        "potential_units_total": 0,
        "potential_units_by_status": {"ok": 0, "partial": 0, "failed": 0},
        "area_ha_total": 0.0,
        "area_ha_avg": None,
        "aoi_count": 0,
        "first_calc_at": None,
        "last_calc_at": None,
    }

    aoi = client.get("/analytics/aoi")
    assert aoi.status_code == 200
    assert aoi.json() == {"items": [], "total": 0, "limit": 50, "offset": 0}

    yearly = client.get("/analytics/yearly")
    assert yearly.status_code == 200
    assert yearly.json() == []

    changes = client.get("/analytics/changes")
    assert changes.status_code == 200
    assert changes.json() == {
        "items": [],
        "totals": {
            "events": 0,
            "calcs": 0,
            "area_ha_sum": 0.0,
            "delta_c_tc_sum": 0.0,
        },
    }


# ------------------------------- наполненная БД -------------------------------


def test_summary_after_seeded_reports(
    client: TestClient, session_factory: sessionmaker
) -> None:
    """Сводка считает точные суммы, средние и даты по 4 отчётам."""
    _seed_reports(session_factory, client_session_hash(client))

    body = client.get("/analytics/summary").json()
    assert body["calcs_total"] == 4
    assert body["by_status"] == {"ok": 2, "partial": 1, "failed": 1}
    assert body["potential_units_total"] == 450
    assert body["potential_units_by_status"] == {
        "ok": 400,
        "partial": 50,
        "failed": 0,
    }
    assert body["area_ha_total"] == pytest.approx(4600.0)
    assert body["area_ha_avg"] == pytest.approx(1150.0)
    assert body["aoi_count"] == 4
    assert body["first_calc_at"] is not None
    assert body["last_calc_at"] is not None
    assert body["first_calc_at"] <= body["last_calc_at"]

    # Ответ валидируется схемой контракта аналитики.
    SummaryResponse.model_validate(body)


def test_aoi_stats_and_attribution(
    client: TestClient, session_factory: sessionmaker
) -> None:
    """Агрегаты по AOI, пагинация и атрибуция Q multi-AOI расчёта."""
    _seed_reports(session_factory, client_session_hash(client))

    body = client.get("/analytics/aoi").json()
    assert body["total"] == 4
    assert body["limit"] == 50
    assert body["offset"] == 0
    assert [item["aoi_id"] for item in body["items"]] == [
        "RU_MORDOVIA_03",
        "RU_TVER_01",
        "RU_VOLOGDA_02",
        "UNKNOWN_AOI_99",
    ]

    items = {item["aoi_id"]: item for item in body["items"]}

    tver = items["RU_TVER_01"]
    assert tver["calcs"] == 2
    assert tver["ok_calcs"] == 2
    assert tver["partial_calcs"] == 0
    assert tver["failed_calcs"] == 0
    # 100 из одно-AOI расчёта + 300 из multi-AOI (атрибуция).
    assert tver["potential_units_sum"] == 400
    assert tver["observed_calcs"] == 2
    assert tver["observed_area_ha"] == pytest.approx(2000.0)
    assert tver["total_tc_sum"] == pytest.approx(200000.0)
    assert tver["current_tc_ha_weighted"] == pytest.approx(100.0)

    vologda = items["RU_VOLOGDA_02"]
    assert vologda["calcs"] == 1
    assert vologda["ok_calcs"] == 1
    assert vologda["potential_units_sum"] == 300
    assert vologda["observed_calcs"] == 1
    assert vologda["observed_area_ha"] == pytest.approx(2000.0)
    assert vologda["total_tc_sum"] == pytest.approx(400000.0)
    assert vologda["current_tc_ha_weighted"] == pytest.approx(200.0)

    mordovia = items["RU_MORDOVIA_03"]
    assert mordovia["calcs"] == 1
    assert mordovia["ok_calcs"] == 0
    assert mordovia["partial_calcs"] == 1
    assert mordovia["failed_calcs"] == 0
    assert mordovia["potential_units_sum"] == 50
    # observed_* учитывают только status='ok'.
    assert mordovia["observed_calcs"] == 0
    assert mordovia["observed_area_ha"] == pytest.approx(0.0)
    assert mordovia["total_tc_sum"] == pytest.approx(25000.0)
    assert mordovia["current_tc_ha_weighted"] == pytest.approx(50.0)

    unknown = items["UNKNOWN_AOI_99"]
    assert unknown["calcs"] == 1
    assert unknown["failed_calcs"] == 1
    assert unknown["potential_units_sum"] == 0
    assert unknown["observed_calcs"] == 0
    assert unknown["observed_area_ha"] == pytest.approx(0.0)
    assert unknown["total_tc_sum"] == pytest.approx(0.0)
    assert unknown["current_tc_ha_weighted"] is None

    # Атрибуция: сумма по AOI (750) больше уникальных единиц в сводке (450).
    summary_total = client.get("/analytics/summary").json()["potential_units_total"]
    assert summary_total == 450
    assert sum(item["potential_units_sum"] for item in body["items"]) == 750

    # Пагинация: total не зависит от страницы.
    page1 = client.get("/analytics/aoi?limit=2&offset=0").json()
    assert page1["total"] == 4
    assert [item["aoi_id"] for item in page1["items"]] == [
        "RU_MORDOVIA_03",
        "RU_TVER_01",
    ]
    page2 = client.get("/analytics/aoi?limit=2&offset=2").json()
    assert page2["total"] == 4
    assert [item["aoi_id"] for item in page2["items"]] == [
        "RU_VOLOGDA_02",
        "UNKNOWN_AOI_99",
    ]
    page3 = client.get("/analytics/aoi?limit=2&offset=4").json()
    assert page3["total"] == 4
    assert page3["items"] == []

    AoiStatsResponse.model_validate(body)


def test_yearly_stats_after_seeded_reports(
    client: TestClient, session_factory: sessionmaker
) -> None:
    """Годовой ряд: суммы и средние по годам, сортировка по году."""
    _seed_reports(session_factory, client_session_hash(client))

    rows = client.get("/analytics/yearly").json()
    assert [row["year"] for row in rows] == [2019, 2020, 2021]

    assert rows[0]["calcs"] == 2
    assert rows[0]["avg_stock_tc_ha"] == pytest.approx(150.0)
    assert rows[0]["delta_tc_ha_sum"] == pytest.approx(0.0)
    assert rows[0]["emissions_t_co2e_sum"] == pytest.approx(0.0)

    assert rows[1]["calcs"] == 3
    assert rows[1]["avg_stock_tc_ha"] == pytest.approx(370.0 / 3.0)
    assert rows[1]["delta_tc_ha_sum"] == pytest.approx(20.0)
    assert rows[1]["emissions_t_co2e_sum"] == pytest.approx(-73.332)

    assert rows[2]["calcs"] == 3
    assert rows[2]["avg_stock_tc_ha"] == pytest.approx(391.0 / 3.0)
    assert rows[2]["delta_tc_ha_sum"] == pytest.approx(21.0)
    assert rows[2]["emissions_t_co2e_sum"] == pytest.approx(-76.998)

    for row in rows:
        YearlyStat.model_validate(row)


def test_changes_stats_after_seeded_reports(
    client: TestClient, session_factory: sessionmaker
) -> None:
    """Изменения: разбивка по причине и итоги по всем событиям."""
    _seed_reports(session_factory, client_session_hash(client))

    body = client.get("/analytics/changes").json()
    assert [item["cause_status"] for item in body["items"]] == [
        "deforestation",
        "fire",
    ]
    items = {item["cause_status"]: item for item in body["items"]}

    deforestation = items["deforestation"]
    assert deforestation["events"] == 2
    assert deforestation["calcs"] == 2
    assert deforestation["area_ha_sum"] == pytest.approx(30.0)
    assert deforestation["delta_c_tc_sum"] == pytest.approx(-13.0)
    assert deforestation["share_of_total_avg"] == pytest.approx(0.55)

    fire = items["fire"]
    assert fire["events"] == 2
    assert fire["calcs"] == 2
    assert fire["area_ha_sum"] == pytest.approx(7.0)
    assert fire["delta_c_tc_sum"] == pytest.approx(-3.0)
    assert fire["share_of_total_avg"] == pytest.approx(0.15)

    assert body["totals"] == {
        "events": 4,
        "calcs": 3,
        "area_ha_sum": pytest.approx(37.0),
        "delta_c_tc_sum": pytest.approx(-16.0),
    }

    ChangesStatsResponse.model_validate(body)


# ------------------------------- валидация параметров -------------------------------


def test_aoi_limit_bounds(client: TestClient) -> None:
    """``limit`` вне 1..200 и отрицательный ``offset`` дают 422."""
    assert client.get("/analytics/aoi?limit=0").status_code == 422
    assert client.get("/analytics/aoi?limit=500").status_code == 422
    assert client.get("/analytics/aoi?offset=-1").status_code == 422
    assert client.get("/analytics/aoi?limit=1").status_code == 200
    assert client.get("/analytics/aoi?limit=200").status_code == 200

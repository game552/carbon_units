"""Расчёт по справочникам из БД (E4).

Проверяем, что ``calculate_and_save`` считает по данным БД (``aoi``,
``baseline``, ``parameters``, ``catalog``), результат совпадает с CSV-путём,
правка справочника меняет результат и ``input_hash``, неполные справочники
дают валидный ``failed``-отчёт, а ``calculate()`` без ``reference`` попрежнему
работает по ``app/data``. Все тесты используют in-memory SQLite — боевая
``var/app.db`` не создаётся и не изменяется.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.schemas.report import Report, ReportStatus, report_json_schema
from app.api.schemas.request import CalculateRequest
from app.core.reference import (
    DB_SOURCE_NAME,
    ReferenceData,
    ReferenceDataUnavailable,
)
from app.db import models, repository
from app.db.base import Base
from app.service import calc_service
from app.service.aoi_service import list_aois
from conftest import requires_data
from test_contract import validate_json

REPO_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = REPO_ROOT / "app" / "data"

# Боевые файлы БД: тесты не должны их создавать или менять.
PROD_DB_PATHS = (REPO_ROOT / "var" / "app.db", REPO_ROOT / "app" / "data" / "app.db")


def _db_signature(path: Path) -> tuple[bool, int, int] | None:
    """Отпечаток файла БД: наличие, размер и mtime (``None`` — файла нет)."""
    try:
        stat = path.stat()
    except OSError:
        return None
    return (True, stat.st_size, stat.st_mtime_ns)


@pytest.fixture(autouse=True)
def _guard_prod_db(monkeypatch: pytest.MonkeyPatch):
    """Guard: ни один тест модуля не трогает боевую БД на диске."""
    before = {path: _db_signature(path) for path in PROD_DB_PATHS}
    # Слой БД по умолчанию не должен открывать файл даже случайно.
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    try:
        yield
    finally:
        after = {path: _db_signature(path) for path in PROD_DB_PATHS}
        assert after == before, "тест изменил боевую БД на диске"


@pytest.fixture()
def session_factory() -> sessionmaker:
    """Фабрика сессий поверх in-memory SQLite со схемой из моделей."""
    engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    try:
        yield sessionmaker(bind=engine, expire_on_commit=False)
    finally:
        engine.dispose()


@pytest.fixture()
def seeded_session(session_factory: sessionmaker) -> Session:
    """Сессия с импортированными справочниками из ``app/data``."""
    with session_factory() as session:
        repository.ensure_reference_data(session=session)
        session.commit()
        yield session


def _aoi_geometry(aoi_id: str) -> dict[str, Any]:
    """Геометрия AOI из ``areas.geojson`` (эталон для запроса)."""
    payload = json.loads((DATA_DIR / "areas.geojson").read_text(encoding="utf-8"))
    for feature in payload["features"]:
        if feature.get("properties", {}).get("aoi_id") == aoi_id:
            return feature["geometry"]
    raise AssertionError(f"AOI {aoi_id} отсутствует в areas.geojson")


def _request(
    aoi_id: str = "RU_TVER_01",
    year_start: int = 2019,
    year_end: int = 2024,
) -> CalculateRequest:
    """Валидированный запрос на расчёт по одному AOI."""
    return CalculateRequest(
        geometry=_aoi_geometry(aoi_id),
        year_start=year_start,
        year_end=year_end,
        aoi_ids=[aoi_id],
    )


def _comparable(report: Report) -> dict[str, Any]:
    """Поля отчёта, не зависящие от источника справочников.

    ``sources``/``dates``/``calc_id`` различаются по определению: провенанс
    БД и CSV разный, метка времени и id — тоже.
    """
    payload = report.model_dump(mode="json")
    for key in ("calc_id", "sources", "dates"):
        payload.pop(key, None)
    return payload


@requires_data
def test_db_calculation_matches_csv(seeded_session: Session):
    """Справочники из БД дают тот же отчёт, что CSV-путь на тех же данных."""
    request = _request()

    csv_report = calc_service.calculate(request)
    db_report = calc_service.calculate_and_save(request, seeded_session)
    seeded_session.commit()

    assert csv_report.status is ReportStatus.OK
    assert db_report.status is ReportStatus.OK
    assert _comparable(db_report) == _comparable(csv_report)
    assert db_report.units.potential_units == csv_report.units.potential_units


@requires_data
def test_parameter_edit_changes_result_and_hash(seeded_session: Session):
    """Правка ``parameters.value`` меняет расчёт и ``input_hash``."""
    request = _request()
    first = calc_service.calculate_and_save(request, seeded_session)
    seeded_session.commit()
    first_hash = repository.get_calc(str(first.calc_id), session=seeded_session)[
        "input_hash"
    ]

    parameter = seeded_session.get(models.Parameter, "CF_AGB")
    assert parameter is not None
    parameter.value = "0.94"
    seeded_session.commit()

    second = calc_service.calculate_and_save(request, seeded_session)
    seeded_session.commit()
    second_hash = repository.get_calc(str(second.calc_id), session=seeded_session)[
        "input_hash"
    ]

    assert second.params.cf_agb == pytest.approx(0.94)
    assert second.stock.current_tc_ha == pytest.approx(
        first.stock.current_tc_ha * (0.94 / 0.47)
    )
    assert second_hash != first_hash
    assert second.calc_id != first.calc_id


@requires_data
def test_baseline_edit_changes_result(seeded_session: Session):
    """Правка запаса в ``baseline`` меняет базовую линию и результат."""
    request = _request()
    first = calc_service.calculate_and_save(request, seeded_session)
    seeded_session.commit()

    # Для запроса 2019–2024 базовая линия берёт запас на 2019 год из строки
    # с ``year_start=2019`` (``stock_start``), поэтому правим именно её.
    row = (
        seeded_session.query(models.Baseline)
        .filter_by(aoi_id="RU_TVER_01", pool="AGB", year_start=2019)
        .one()
    )
    row.stock_start_tc_ha = float(row.stock_start_tc_ha) + 10.0
    seeded_session.commit()

    second = calc_service.calculate_and_save(request, seeded_session)
    seeded_session.commit()

    assert first.units.r_t_co2e is not None
    assert second.units.r_t_co2e is not None
    assert second.units.r_t_co2e != pytest.approx(first.units.r_t_co2e)
    # Сдвиг запаса на 10 т C/га на площади AOI (все 44/12) — E_base меняется.
    shift = first.input.area_ha * 10.0 * first.params.c_to_co2
    assert second.units.r_t_co2e == pytest.approx(first.units.r_t_co2e + shift)


@requires_data
def test_empty_reference_returns_failed_not_500(seeded_session: Session):
    """Очищенные справочники — валидный ``failed``-отчёт с причиной."""
    for model in (
        models.Baseline,
        models.Parameter,
        models.Catalog,
        models.Aoi,
        models.Source,
        models.ReferenceImport,
    ):
        seeded_session.query(model).delete()
    seeded_session.commit()

    report = calc_service.calculate_and_save(_request(), seeded_session)
    seeded_session.commit()

    assert report.status is ReportStatus.FAILED
    assert report.units.potential_units == 0
    assert "БД" in (report.status_reason or "")
    assert report.sources and report.sources[0].name == DB_SOURCE_NAME
    validate_json(report.model_dump(mode="json"), report_json_schema())


@requires_data
def test_calculate_without_reference_uses_csv():
    """Регресс: ``calculate()`` без ``reference`` читает ``app/data``."""
    report = calc_service.calculate(_request())

    assert report.status is ReportStatus.OK
    names = {source.name for source in report.sources}
    assert "Базовая линия методики (baseline.csv)" in names
    assert "Параметры методики (parameters.csv)" in names
    assert DB_SOURCE_NAME not in names


@requires_data
def test_list_aois_from_db(seeded_session: Session):
    """БД отдаёт 4 AOI с геометрией; пустая БД — пустой список."""
    items = list_aois(session=seeded_session)

    assert len(items) == 4
    assert {item["aoi_id"] for item in items} == {
        "RU_TVER_01",
        "RU_VOLOGDA_02",
        "RU_MORDOVIA_03",
        "RU_MORDOVIA_04",
    }
    for item in items:
        assert item["area_ha"] > 0
        assert item["geometry"]["type"] in ("Polygon", "MultiPolygon")

    # Отдельная in-memory БД: StaticPool в фикстуре делит одно соединение,
    # поэтому «пустоту» проверяем на независимом движке.
    empty_engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(empty_engine)
    try:
        with sessionmaker(bind=empty_engine)() as empty_session:
            assert list_aois(session=empty_session) == []
    finally:
        empty_engine.dispose()


@requires_data
def test_db_sources_contain_fingerprint_and_contract(seeded_session: Session):
    """В БД-режиме провенанс содержит «Справочники БД» и контракт 1.2 цел."""
    report = calc_service.calculate_and_save(_request(), seeded_session)
    seeded_session.commit()

    db_sources = [source for source in report.sources if source.name == DB_SOURCE_NAME]
    assert len(db_sources) == 1
    reference = ReferenceData.from_db(seeded_session)
    assert db_sources[0].sha256 == reference.fingerprint()
    assert db_sources[0].version == "db"

    body = report.model_dump(mode="json")
    validate_json(body, report_json_schema())
    assert Report.model_validate(body).schema_version == "1.2"


@requires_data
def test_from_db_raises_on_missing_geometry(session_factory: sessionmaker):
    """Неполные справочники в БД — ``ReferenceDataUnavailable`` с причиной."""
    with session_factory() as session:
        session.add(models.Parameter(parameter="CF_AGB", value="0.47"))
        session.commit()

        with pytest.raises(ReferenceDataUnavailable) as exc:
            ReferenceData.from_db(session)
        assert "AOI" in exc.value.reason


@requires_data
def test_from_db_caches_per_engine_and_reference_generation():
    """ReferenceData кэшируется по движку; новый импорт сбрасывает кэш."""
    from app.db.session import make_engine

    engine = make_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        with factory() as session:
            repository.ensure_reference_data(session=session)
            session.commit()

            first = ReferenceData.from_db(session)
            second = ReferenceData.from_db(session)
            assert second is first

            repository.ensure_reference_data(session=session, force=True)
            session.commit()
            third = ReferenceData.from_db(session)
            assert third is not first
    finally:
        engine.dispose()

"""Тесты импорта справочников из ``app/data`` в БД (E3).

Проверяют полноту переноса CSV/GeoJSON, идемпотентность повторного импорта,
режим ``--check`` без записи, поведение ``force``/``prune``, понятную ошибку
при отсутствии данных и то, что авто-сидинг на старте API не роняет сервис.

Все тесты работают с in-memory SQLite: боевая БД ``var/app.db`` не создаётся.
"""

from __future__ import annotations

import csv
import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.main import app
from app.db import models, repository
from app.db.base import Base
from app.db.session import get_default_engine, reset_default_engine

REPO_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = REPO_ROOT / "app" / "data"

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


def _csv_rows(relative_path: str) -> list[dict]:
    """Строки CSV из ``app/data`` (BOM-безопасно)."""
    with (DATA_DIR / relative_path).open("r", encoding="utf-8-sig", newline="") as handle:
        return [dict(row) for row in csv.DictReader(handle)]


@pytest.mark.requires_data
def test_seed_imports_all_reference_data(session_factory):
    """Все справочники переносятся в БД, геометрия AOI непустая."""
    with session_factory() as session:
        result = repository.ensure_reference_data(session=session)
        session.commit()

    assert result["seeded"] is True
    assert result["complete"] is True
    counts = result["counts"]
    assert counts["aoi"] == len(_csv_rows("areas.csv"))
    assert counts["aoi_with_geometry"] == counts["aoi"]
    assert counts["sources"] == len(_csv_rows("sources.csv"))
    assert counts["parameters"] == len(_csv_rows("methodology/parameters.csv"))
    assert counts["baseline"] == len(_csv_rows("methodology/baseline.csv"))
    assert counts["catalog"] == len(_csv_rows("file_catalog.csv"))
    assert counts["reference_import"] == len(repository.REFERENCE_FILES)

    with session_factory() as session:
        assert repository.is_reference_complete(session=session) is True

        aois = repository.load_aois(session=session)
        assert len(aois) == counts["aoi"]
        assert all(item["geometry"] and item["geometry_geojson"] for item in aois)
        assert {item["aoi_id"] for item in aois} == {row["aoi_id"] for row in _csv_rows("areas.csv")}

        sources = repository.load_sources(session=session)
        assert len(sources) == counts["sources"]
        assert all(item["source_id"] for item in sources)

        catalog = repository.load_catalog_records(session=session)
        assert len(catalog) == counts["catalog"]
        assert all(isinstance(item["source_ids"], list) for item in catalog)

        baseline = repository.load_baseline(session=session)
        assert len(baseline) == counts["baseline"]
        # reference_mean_2015/2019 разложены в явные годы/значения.
        assert {row["reference_mean_start_year"] for row in baseline} == {2015}
        assert {row["reference_mean_end_year"] for row in baseline} == {2019}
        assert all(row["reference_mean_start_tc_ha"] is not None for row in baseline)
        assert all(row["rate_tc_ha_yr"] is not None for row in baseline)
        assert all(row["clipped_at_zero"] is False for row in baseline)
        # Базовая линия ссылается на загруженные участки.
        assert {row["aoi_id"] for row in baseline} <= {item["aoi_id"] for item in aois}

        parameters = repository.load_parameters(session=session)
        assert len(parameters) == counts["parameters"]


@pytest.mark.requires_data
def test_seed_twice_is_idempotent_and_refreshes_ledger(session_factory):
    """Повторный импорт не плодит строк и обновляет ``reference_import``."""
    with session_factory() as session:
        first = repository.ensure_reference_data(session=session)
        session.commit()
        first_counts = dict(first["counts"])
        ledger_paths = {row.relative_path for row in session.query(models.ReferenceImport)}
        first_imported = session.query(models.ReferenceImport).first().imported_at

        second = repository.ensure_reference_data(session=session)
        session.commit()
        assert second["seeded"] is False
        assert second["counts"] == first_counts

        forced = repository.ensure_reference_data(session=session, force=True)
        session.commit()
        assert forced["seeded"] is True
        assert forced["counts"] == first_counts

        session.expire_all()
        assert session.query(models.Aoi).count() == first_counts["aoi"]
        assert session.query(models.Baseline).count() == first_counts["baseline"]
        assert session.query(models.Catalog).count() == first_counts["catalog"]
        # Журнал: по одной строке на файл, без дублей; время импорта обновилось.
        assert session.query(models.ReferenceImport).count() == len(ledger_paths)
        assert {
            row.relative_path for row in session.query(models.ReferenceImport)
        } == ledger_paths
        assert (
            session.query(models.ReferenceImport).first().imported_at >= first_imported
        )


@pytest.mark.requires_data
def test_check_mode_does_not_write(session_factory):
    """``check=True`` ничего не пишет и корректно сообщает полноту."""
    with session_factory() as session:
        empty = repository.ensure_reference_data(session=session, check=True)
        assert empty["checked"] is True
        assert empty["seeded"] is False
        assert empty["complete"] is False
        assert empty["counts"]["aoi"] == 0
        assert empty["counts"]["reference_import"] == 0
        assert session.query(models.Aoi).count() == 0
        assert session.query(models.ReferenceImport).count() == 0

    with session_factory() as session:
        repository.ensure_reference_data(session=session)
        session.commit()
        ledger_before = {
            row.relative_path: row.imported_at
            for row in session.query(models.ReferenceImport)
        }
        counts_before = session.query(models.Aoi).count()

        checked = repository.ensure_reference_data(session=session, check=True)
        assert checked["checked"] is True
        assert checked["seeded"] is False
        assert checked["complete"] is True
        assert checked["fresh"] is True

        session.expire_all()
        assert session.query(models.Aoi).count() == counts_before
        assert {
            row.relative_path: row.imported_at
            for row in session.query(models.ReferenceImport)
        } == ledger_before


@pytest.mark.requires_data
def test_force_refreshes_without_prune_and_prune_removes_stale(session_factory):
    """``force`` переписывает данные; ``prune`` удаляет строки вне CSV."""
    with session_factory() as session:
        seeded = repository.ensure_reference_data(session=session)
        session.commit()
        counts = dict(seeded["counts"])

        # Строки, которых нет в CSV (имитация устаревших данных).
        session.add(models.Aoi(aoi_id="JUNK_AOI"))
        session.add(models.Source(source_id="JUNK_SOURCE"))
        session.add(models.Parameter(parameter="JUNK_PARAM", value="1"))
        session.add(
            models.Baseline(
                aoi_id="JUNK_AOI",
                pool="AGB",
                year_start=2000,
                year_end=2001,
                stock_start_tc_ha=1.0,
                stock_end_tc_ha=1.0,
                rate_tc_ha_yr=0.0,
            )
        )
        session.add(models.Catalog(relative_path="JUNK/file.tif"))
        session.add(
            models.DataFragment(
                source_id="JUNK_SOURCE",
                role="AGB",
                tile_key="tile",
                request_hash="a" * 16,
            )
        )
        session.commit()

        # force без prune: данные переписаны, лишние строки остаются.
        forced = repository.ensure_reference_data(session=session, force=True)
        session.commit()
        assert forced["seeded"] is True
        assert forced["pruned"] == {}
        assert session.get(models.Aoi, "JUNK_AOI") is not None

        # prune удаляет всё, чего нет в CSV, и возвращает исходные счётчики.
        pruned = repository.ensure_reference_data(
            session=session, force=True, prune=True
        )
        session.commit()
        assert pruned["pruned"]["aoi"] == 1
        assert pruned["pruned"]["sources"] == 1
        assert pruned["pruned"]["parameters"] == 1
        assert pruned["pruned"]["baseline"] == 1
        assert pruned["pruned"]["catalog"] == 1
        assert pruned["counts"] == counts
        assert session.get(models.Aoi, "JUNK_AOI") is None
        assert session.get(models.Source, "JUNK_SOURCE") is None
        assert session.get(models.Parameter, "JUNK_PARAM") is None
        # Фрагменты источника, которого больше нет, удалены до prune sources.
        assert session.query(models.DataFragment).count() == 0


def test_missing_data_dir_raises_clear_error(session_factory, tmp_path):
    """Без каталога данных импорт и проверка дают понятную ошибку."""
    with session_factory() as session:
        with pytest.raises(repository.ReferenceDataError) as exc:
            repository.ensure_reference_data(data_dir=tmp_path, session=session)
        assert "не найдены файлы справочников" in str(exc.value)

        with pytest.raises(repository.ReferenceDataError):
            repository.ensure_reference_data(
                data_dir=tmp_path, session=session, check=True
            )


def test_auto_seed_disabled_by_env(monkeypatch):
    """``AUTO_SEED_REFERENCE=0`` полностью отключает авто-сидинг на старте."""
    calls: list[str] = []
    monkeypatch.setattr(
        repository, "ensure_reference_data", lambda *args, **kwargs: calls.append("seed")
    )
    monkeypatch.setenv("AUTO_SEED_REFERENCE", "0")

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200

    assert calls == []


def test_app_starts_without_reference_data(monkeypatch, tmp_path, caplog):
    """Сбой авто-сидинга логируется, но приложение отвечает на /health."""
    monkeypatch.setenv("AUTO_SEED_REFERENCE", "1")
    monkeypatch.setattr(repository, "DEFAULT_DATA_DIR", tmp_path / "missing-data")
    Base.metadata.create_all(get_default_engine())

    caplog.set_level(logging.ERROR, logger="app.api.main")
    with TestClient(app) as client:
        response = client.get("/health")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}

    assert any("справочник" in record.getMessage() for record in caplog.records)

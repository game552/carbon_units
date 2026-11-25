"""Регрессия: отчёт произвольной геометрии сохраняется при сбое провенанса.

``data_fragment.source_id`` ссылается на ``sources.source_id``. Если нужного
источника в справочнике нет, вставка провенанса падала и «отравляла» сессию:
``save_calc`` получал PendingRollback, а API отдавал 500. Теперь запись
фрагмента идёт в SAVEPOINT и пропускается с предупреждением, а отчёт
сохраняется.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
import shapely
from shapely.geometry import box
from sqlalchemy.orm import sessionmaker

from app.api.schemas.report import ReportStatus
from app.api.schemas.request import CalculateRequest
from app.core import clip
from app.core.coverage import CoverageResult
from app.core.reference import ReferenceData
from app.db import models, repository
from app.db.base import Base
from app.db.session import make_engine
from app.service import remote_part
from app.service.calc_service import calculate_and_save
from conftest import requires_data

# Квадрат на западной кромке растра CCI Твери: внутри покрытия, вне AOI.
LITTLE_RECT = box(32.9094, 56.599, 32.9100, 56.62)

# Идентификатор, которого заведомо нет в ``sources``.
MISSING_SOURCE_ID = "MISSING_SOURCE"


def _geojson(geometry) -> dict:
    """GeoJSON-геометрия для ``CalculateRequest``."""
    payload = json.loads(shapely.to_geojson(geometry))
    return {"type": payload["type"], "coordinates": payload["coordinates"]}


def _request(geometry) -> CalculateRequest:
    return CalculateRequest(
        geometry=_geojson(geometry), year_start=2019, year_end=2024
    )


@pytest.fixture()
def session_factory() -> sessionmaker:
    """In-memory SQLite с включённым FK PRAGMA (как в боевом движке)."""
    engine = make_engine("sqlite://")
    Base.metadata.create_all(engine)
    try:
        yield sessionmaker(bind=engine, expire_on_commit=False)
    finally:
        engine.dispose()


def _fake_coverage(monkeypatch: pytest.MonkeyPatch) -> None:
    """Покрытие фиксируется на ``LITTLE_RECT`` (без реальной сети)."""

    def fake(polygon_or_mapping):
        geometry = (
            polygon_or_mapping
            if not isinstance(polygon_or_mapping, dict)
            else None
        )
        return CoverageResult(
            requested_bbox=tuple(float(value) for value in LITTLE_RECT.bounds),
            effective_bbox=tuple(float(value) for value in LITTLE_RECT.bounds),
            effective_geometry=LITTLE_RECT,
            clipped=bool(geometry is None or geometry != LITTLE_RECT),
            products=(),
            warnings=(),
        )

    monkeypatch.setattr(remote_part.coverage, "coverage_for_polygon", fake)


def _fake_materialize(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    source_id: str,
) -> None:
    """Копирует клипы Твери и пишет провенанс с заданным ``source_id``."""

    def fake_cci(
        base,
        aoi_key,
        polygon_or_bbox,
        years,
        *,
        session=None,
        tile_key="N60E030",
    ):
        target = Path(base) / aoi_key
        target.mkdir(parents=True, exist_ok=True)
        paths = []
        for year in years:
            source = data_dir / "RU_TVER_01" / f"CCI_Biomass_{int(year)}.tif"
            target_path = target / f"CCI_Biomass_{int(year)}.tif"
            shutil.copy(source, target_path)
            if session is not None:
                try:
                    bounds = tuple(float(v) for v in polygon_or_bbox.bounds)
                except AttributeError:
                    bounds = (30.0, 50.0, 40.0, 60.0)
                clip._record(
                    session,
                    source_id=source_id,
                    product=clip.CCI_PRODUCT,
                    role="AGB",
                    url="https://example.invalid/cci.tif",
                    tile_key=tile_key,
                    bbox=bounds,
                    crs="EPSG:4326",
                    resolution_m=clip.CCI_RESOLUTION_M,
                    path=target_path,
                    license_accepted=True,
                    request_hash=f"{int(year):064d}",
                )
            paths.append(target_path)
        return paths

    def fake_gfc(
        base,
        aoi_key,
        polygon_or_bbox,
        *,
        session=None,
        tile_key="60N_030E",
    ):
        target = Path(base) / aoi_key
        target.mkdir(parents=True, exist_ok=True)
        target_path = target / clip.GFC_FILENAME
        shutil.copy(data_dir / "RU_TVER_01" / clip.GFC_FILENAME, target_path)
        return target_path

    def fake_modis(*args, **kwargs):
        return []

    monkeypatch.setattr(remote_part.clip, "materialize_cci", fake_cci)
    monkeypatch.setattr(remote_part.clip, "materialize_gfc", fake_gfc)
    monkeypatch.setattr(remote_part.clip, "materialize_modis", fake_modis)


@requires_data
def test_calculate_and_save_persists_report_when_source_missing(
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: sessionmaker,
):
    """Провенанс пропущен (нет источника) — отчёт всё равно сохранён в БД."""
    monkeypatch.setenv("REQUESTS_DIR", str(tmp_path / "requests"))
    _fake_coverage(monkeypatch)
    _fake_materialize(data_dir, monkeypatch, source_id=MISSING_SOURCE_ID)

    reference = ReferenceData.from_csv(data_dir=data_dir)
    session = session_factory()
    try:
        report = calculate_and_save(
            _request(LITTLE_RECT), session, reference=reference
        )
        # Ошибка провенанса не должна дойти до вызывающего кода (500).
        session.commit()

        assert report.status in (ReportStatus.OK, ReportStatus.PARTIAL)
        # Произвольная геометрия считается как синтетический остаток RECT_*.
        assert any(
            aoi_id.startswith("RECT_") for aoi_id in report.input.aoi_ids
        )

        stored = repository.get_calc(str(report.calc_id), session=session)
        assert stored is not None
        assert stored["status"] in ("ok", "partial")
        assert stored["report"]["calc_id"] == str(report.calc_id)
        assert stored["report"]["input"]["aoi_ids"] == report.input.aoi_ids

        # Провенанс не записан (источника нет), но фрагмент не «сломал» БД.
        assert (
            repository.list_data_fragments(
                source_id=MISSING_SOURCE_ID, session=session
            )
            == []
        )
    finally:
        session.close()


@requires_data
def test_calculate_and_save_writes_fragment_when_source_exists(
    tmp_path: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: sessionmaker,
):
    """Happy-path не сломан: при наличии источника провенанс пишется."""
    monkeypatch.setenv("REQUESTS_DIR", str(tmp_path / "requests"))
    _fake_coverage(monkeypatch)
    _fake_materialize(data_dir, monkeypatch, source_id="CCI_V7")

    reference = ReferenceData.from_csv(data_dir=data_dir)
    session = session_factory()
    try:
        session.add(models.Source(source_id="CCI_V7", product="ESA CCI Biomass"))
        session.commit()

        report = calculate_and_save(
            _request(LITTLE_RECT), session, reference=reference
        )
        session.commit()

        assert report.status in (ReportStatus.OK, ReportStatus.PARTIAL)
        fragments = repository.list_data_fragments(
            source_id="CCI_V7", session=session
        )
        assert fragments
        assert all(row["status"] == "ok" for row in fragments)
    finally:
        session.close()

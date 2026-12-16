"""Тесты провенанса фрагментов: репозиторий (in-memory SQLite) и файловый кэш."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import models, repository
from app.db.base import Base
from app.db.session import make_engine

# Образец валидного отчёта для проверки «сессия жива после ошибки FK».
SAMPLE_REPORT = Path(__file__).resolve().parent / "fixtures" / "sample_report.json"


@pytest.fixture()
def session() -> Session:
    """Сессия поверх in-memory SQLite с источником в справочнике."""
    engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    db = factory()
    db.add(models.Source(source_id="CCI_V7", product="ESA CCI Biomass"))
    db.add(models.Source(source_id="GFC_2025_V113", product="Hansen GFC"))
    db.commit()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def _fragment(**overrides: object) -> dict:
    row = {
        "source_id": "CCI_V7",
        "product": "ESA CCI Biomass AGB/AGB_SD v7.0",
        "role": "AGB",
        "url": "https://example.invalid/tile.tif",
        "tile_key": "N60E030",
        "bbox_west": 30.0,
        "bbox_south": 50.0,
        "bbox_east": 40.0,
        "bbox_north": 60.0,
        "crs": "EPSG:4326",
        "resolution_m": 100.0,
        "sha256": "a" * 64,
        "size_bytes": 1024,
        "local_path": "var/fragments/CCI_V7/N60E030/AGB.tif",
        "status": "ok",
        "license_accepted": True,
        "request_hash": "b" * 64,
    }
    row.update(overrides)
    return row


def test_upsert_is_idempotent_by_identity_key(session: Session):
    """Повторный upsert обновляет строку, а не создаёт дубль."""
    first = repository.upsert_data_fragment(_fragment(), session=session)
    second = repository.upsert_data_fragment(
        _fragment(sha256="c" * 64, size_bytes=2048, status="cached"),
        session=session,
    )

    assert first["id"] == second["id"]
    assert second["sha256"] == "c" * 64
    assert second["size_bytes"] == 2048
    assert second["status"] == "cached"
    assert len(list(session.scalars(select(models.DataFragment)).all())) == 1


def test_get_and_list_data_fragments(session: Session):
    """get по ключу и list с фильтрами возвращают сохранённые поля."""
    repository.upsert_data_fragment(_fragment(), session=session)
    repository.upsert_data_fragment(
        _fragment(
            source_id="GFC_2025_V113",
            product="Hansen GFC lossyear",
            role="lossyear",
            tile_key="60N_030E",
            request_hash="d" * 64,
            license_accepted=False,
            size_bytes=None,
            resolution_m=None,
        ),
        session=session,
    )

    found = repository.get_data_fragment(
        "CCI_V7", "N60E030", "AGB", "b" * 64, session=session
    )
    assert found is not None
    assert found["product"] == "ESA CCI Biomass AGB/AGB_SD v7.0"
    assert found["bbox_west"] == 30.0
    assert found["license_accepted"] is True
    assert found["created_at"] is not None

    assert (
        repository.get_data_fragment(
            "CCI_V7", "N60E030", "AGB", "x" * 64, session=session
        )
        is None
    )

    all_rows = repository.list_data_fragments(session=session)
    assert [row["source_id"] for row in all_rows] == ["CCI_V7", "GFC_2025_V113"]

    gfc_rows = repository.list_data_fragments(
        source_id="GFC_2025_V113", session=session
    )
    assert len(gfc_rows) == 1
    assert gfc_rows[0]["license_accepted"] is False
    assert gfc_rows[0]["size_bytes"] is None

    assert (
        repository.list_data_fragments(
            source_id="GFC_2025_V113", role="AGB", session=session
        )
        == []
    )


def test_record_commits_provenance_in_separate_session_for_file_db(
    tmp_path: Path,
) -> None:
    """Для файловой БД провенанс коммитится сразу, не растягивая транзакцию."""
    from app.core import clip
    from app.db.session import make_engine

    engine = make_engine(f"sqlite:///{(tmp_path / 'app.db').as_posix()}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as setup:
        setup.add(models.Source(source_id="CCI_V7", product="ESA CCI Biomass"))
        setup.commit()

    raster = tmp_path / "fragment.bin"
    raster.write_bytes(b"fragment-bytes")
    caller = factory()
    try:
        # Открытая транзакция чтения в вызывающей сессии не должна мешать
        # отдельному короткому коммиту провенанса.
        assert caller.query(models.Source).count() == 1
        clip._record(
            caller,
            source_id="CCI_V7",
            product="ESA CCI Biomass AGB/AGB_SD v7.0",
            role="AGB",
            url="https://example.invalid/tile.tif",
            tile_key="N60E030",
            bbox=(30.0, 50.0, 40.0, 60.0),
            crs="EPSG:4326",
            resolution_m=100.0,
            path=raster,
            license_accepted=True,
            request_hash="b" * 64,
        )
        with factory() as other:
            rows = other.scalars(select(models.DataFragment)).all()
            assert [row.source_id for row in rows] == ["CCI_V7"]
    finally:
        caller.close()
        engine.dispose()


def test_delete_data_fragments_by_request_hash(session: Session):
    """Удаление каталога запроса удаляет его строки провенанса, чужие остаются."""
    repository.upsert_data_fragment(_fragment(request_hash="old"), session=session)
    repository.upsert_data_fragment(
        _fragment(request_hash="new", tile_key="N60E031"), session=session
    )

    assert repository.delete_data_fragments(["old"], session=session) == 1
    remaining = list(session.scalars(select(models.DataFragment)).all())
    assert [row.request_hash for row in remaining] == ["new"]


def test_upsert_requires_identity_fields(session: Session):
    """Без обязательных полей ключа — понятная ошибка."""
    with pytest.raises(ValueError):
        repository.upsert_data_fragment(_fragment(tile_key=""), session=session)
    with pytest.raises(ValueError):
        repository.upsert_data_fragment(_fragment(request_hash=None), session=session)


def test_upsert_rejects_unknown_fields(session: Session):
    """Неизвестные колонки не должны молча теряться."""
    with pytest.raises(ValueError):
        repository.upsert_data_fragment(_fragment(unknown="x"), session=session)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, True),
        (False, False),
        ("true", True),
        ("TRUE", True),
        ("1", True),
        ("false", False),
        ("False", False),
        ("0", False),
    ],
)
def test_license_accepted_parsed_strictly(session: Session, value, expected):
    """bool и строки "true"/"false"/"1"/"0" разбираются в правильный флаг."""
    saved = repository.upsert_data_fragment(
        _fragment(license_accepted=value), session=session
    )
    assert saved["license_accepted"] is expected


@pytest.mark.parametrize("value", ["yes", "no", "", None, 2])
def test_license_accepted_rejects_ambiguous_values(session: Session, value):
    """Неоднозначные значения license_accepted — ``ValueError``, не True."""
    with pytest.raises(ValueError):
        repository.upsert_data_fragment(
            _fragment(license_accepted=value), session=session
        )


def test_repository_exports_fragment_api():
    """Публичный API фрагментов объявлен в ``__all__`` репозитория."""
    assert {
        "upsert_data_fragment",
        "get_data_fragment",
        "list_data_fragments",
        "source_exists",
    }.issubset(set(repository.__all__))


def test_missing_source_does_not_poison_session():
    """FK на отсутствующий источник откатывает только вставку фрагмента.

    Сессия остаётся рабочей: расчёт (``calc``) вставляется и коммитится.
    """
    engine = make_engine("sqlite://")  # in-memory + PRAGMA foreign_keys=ON
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, expire_on_commit=False)()
    try:
        # В ``sources`` нет CCI_V7: вставка фрагмента должна упасть по FK.
        with pytest.raises(IntegrityError):
            repository.upsert_data_fragment(_fragment(), session=db)

        # Ошибка не «отравила» сессию: она активна и готова к записи.
        assert db.is_active
        assert db.scalar(select(models.DataFragment)) is None

        report = json.loads(SAMPLE_REPORT.read_text(encoding="utf-8"))
        calc_id = repository.save_calc(report, session=db)
        db.commit()

        stored = repository.get_calc(calc_id, session=db)
        assert stored is not None
        assert stored["calc_id"] == calc_id
    finally:
        db.close()
        engine.dispose()


def test_fragment_written_after_missing_source_error_when_source_added():
    """После отката savepoint можно добавить источник и записать фрагмент."""
    engine = make_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, expire_on_commit=False)()
    try:
        with pytest.raises(IntegrityError):
            repository.upsert_data_fragment(_fragment(), session=db)

        # Транзакция цела: добавляем источник и повторяем запись.
        db.add(models.Source(source_id="CCI_V7", product="ESA CCI Biomass"))
        db.flush()
        saved = repository.upsert_data_fragment(_fragment(), session=db)
        db.commit()

        assert saved["source_id"] == "CCI_V7"
        assert (
            repository.get_data_fragment(
                "CCI_V7", "N60E030", "AGB", "b" * 64, session=db
            )
            is not None
        )
    finally:
        db.close()
        engine.dispose()

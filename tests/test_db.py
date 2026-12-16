"""Тесты слоя персистентности (срез S9): модели, репозиторий, Alembic.

Все тесты работают с временной или in-memory SQLite: боевая БД
(``var/app.db`` и тем более ``app/data/app.db``) не создаётся и не трогается.
"""

from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import models, repository
from app.db.session import (
    get_database_url,
    get_default_engine,
    is_memory_url,
    make_engine,
    make_session_factory,
    reset_default_engine,
)
from app.db.base import Base

REPO_ROOT = Path(__file__).resolve().parents[1]
ALEMBIC_INI = REPO_ROOT / "alembic.ini"
SAMPLE_REPORT = Path(__file__).resolve().parent / "fixtures" / "sample_report.json"

# Полный набор таблиц слоя БД.
EXPECTED_TABLES = {
    "aoi",
    "baseline",
    "parameters",
    "sources",
    "catalog",
    "reference_import",
    "calc",
    "calc_stock",
    "calc_stock_by_aoi",
    "calc_yearly",
    "calc_units",
    "calc_uncertainty",
    "calc_change",
    "calc_source",
    "calc_input_aoi",
    "calc_warning",
}

# Боевые файлы БД: тесты не должны их создавать.
PROD_DB_PATHS = (REPO_ROOT / "var" / "app.db", REPO_ROOT / "app" / "data" / "app.db")


@pytest.fixture(autouse=True)
def _isolate_default_engine(monkeypatch):
    """Guard: тесты слоя БД не создают и не трогают боевую БД.

    ``DATABASE_URL`` принудительно указывает на in-memory SQLite, а движок
    по умолчанию сбрасывается до и после теста: случайное обращение к
    репозиторию без явной сессии не откроет файловую базу.
    """
    existed = {path: path.exists() for path in PROD_DB_PATHS}
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    reset_default_engine()
    try:
        yield
    finally:
        reset_default_engine()
        assert {path: path.exists() for path in PROD_DB_PATHS} == existed


@pytest.fixture()
def engine():
    """In-memory SQLite, живущая в пределах одного соединения (StaticPool)."""
    eng = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(eng)
    try:
        yield eng
    finally:
        eng.dispose()


@pytest.fixture()
def fresh_engine():
    """Пустая in-memory SQLite без предварительного create_all (для Alembic)."""
    eng = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    try:
        yield eng
    finally:
        eng.dispose()


@pytest.fixture()
def session(engine):
    """Сессия поверх тестового движка."""
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as sess:
        yield sess


@pytest.fixture()
def sample_report() -> dict:
    """Образец отчёта из фикстур S1."""
    return json.loads(SAMPLE_REPORT.read_text(encoding="utf-8"))


def _alembic_config(url: str | None = None):
    """Конфиг Alembic с явным script_location (не зависит от cwd)."""
    from alembic.config import Config

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    if url is not None:
        cfg.set_main_option("sqlalchemy.url", url)
    return cfg


# ------------------------------- схемы -------------------------------

def test_create_all_creates_all_tables(engine):
    """create_all из метаданных создаёт все таблицы."""
    names = set(inspect(engine).get_table_names())
    assert EXPECTED_TABLES <= names


def test_alembic_upgrade_head(fresh_engine):
    """`alembic upgrade head` создаёт все таблицы на чистой SQLite."""
    from alembic import command

    cfg = _alembic_config()
    with fresh_engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "head")

    names = set(inspect(fresh_engine).get_table_names())
    assert EXPECTED_TABLES <= names


def test_alembic_downgrade_base(fresh_engine):
    """`downgrade base` в SQLite удаляет все таблицы (drop поддерживается)."""
    from alembic import command

    cfg = _alembic_config()
    with fresh_engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "head")
    with fresh_engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "base")

    names = set(inspect(fresh_engine).get_table_names())
    # Служебная alembic_version может остаться; проверяем только таблицы схемы.
    assert not (EXPECTED_TABLES & names), names


def test_migrations_match_models_no_drift(fresh_engine):
    """После `upgrade head` схема БД совпадает с метаданными моделей.

    ``compare_type=True`` включает сравнение типов. SQLite не отражает часть
    ограничений (имена FK/уникальностей), поэтому дрейф проверяется по
    таблицам, колонкам, типам и индексам — их ``compare_metadata`` видит.
    """
    from alembic import command
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext

    cfg = _alembic_config()
    with fresh_engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "head")

    with fresh_engine.connect() as conn:
        context = MigrationContext.configure(conn, opts={"compare_type": True})
        diffs = compare_metadata(context, Base.metadata)

    assert diffs == []


# ------------------------------- calc -------------------------------

def test_save_and_get_calc_roundtrip(session, sample_report):
    """Отчёт сохраняется и читается обратно без потери данных."""
    calc_id = repository.save_calc(sample_report, session=session)
    session.commit()

    stored = repository.get_calc(calc_id, session=session)
    assert stored is not None
    assert stored["calc_id"] == sample_report["calc_id"]
    assert stored["status"] == sample_report["status"]
    assert stored["report"] == sample_report
    assert stored["created_at"] is not None


def test_save_calc_idempotent_by_input_hash(session, sample_report):
    """Повторное сохранение того же расчёта возвращает тот же calc_id."""
    first = repository.save_calc(sample_report, session=session)
    session.commit()

    # Другой calc_id, но тот же вход — идемпотентность по input_hash.
    changed = dict(sample_report)
    changed["calc_id"] = "00000000-0000-4000-8000-000000000001"
    second = repository.save_calc(changed, session=session)
    session.commit()

    assert second == first
    assert repository.find_by_input_hash(
        repository.compute_input_hash(sample_report), session=session
    ) == first
    assert session.query(models.CalcResult).count() == 1


def test_find_by_input_hash_missing(session):
    """Неизвестный хеш не находится."""
    assert repository.find_by_input_hash("0" * 64, session=session) is None
    assert repository.get_calc("no-such-id", session=session) is None


# ------------------------- хеш входа и провенанс -------------------------

def _report_without_sources(sample_report: dict) -> dict:
    """Отчёт без блока ``sources`` (только вход, параметры и версия схемы)."""
    return {key: sample_report[key] for key in ("input", "params", "schema_version")}


def test_input_hash_includes_source_provenance(sample_report):
    """Провенанс источников входит в хеш; порядок источников не важен."""
    base = repository.compute_input_hash(sample_report)
    assert repository.compute_input_hash(copy.deepcopy(sample_report)) == base

    changed_sha = copy.deepcopy(sample_report)
    changed_sha["sources"][0]["sha256"] = "0" * 64
    assert repository.compute_input_hash(changed_sha) != base

    changed_version = copy.deepcopy(sample_report)
    changed_version["sources"][1]["version"] = "2024-09"
    assert repository.compute_input_hash(changed_version) != base

    reordered = copy.deepcopy(sample_report)
    reordered["sources"].reverse()
    assert repository.compute_input_hash(reordered) == base


def test_input_hash_fingerprint_without_sources(sample_report):
    """Без ``sources`` провенанс задаётся аргументом ``fingerprint``."""
    report = _report_without_sources(sample_report)
    no_fingerprint = repository.compute_input_hash(report)
    first = repository.compute_input_hash(report, fingerprint="baseline:aaa")
    second = repository.compute_input_hash(report, fingerprint="baseline:bbb")

    assert len({no_fingerprint, first, second}) == 3
    assert repository.compute_input_hash(report, fingerprint="baseline:aaa") == first
    # При наличии sources аргумент fingerprint игнорируется.
    assert (
        repository.compute_input_hash(sample_report, fingerprint="baseline:aaa")
        == repository.compute_input_hash(sample_report)
    )


def test_input_hash_requires_core_fields(sample_report):
    """Отсутствующие или пустые input/params/schema_version — ошибка."""
    for key in ("input", "params", "schema_version"):
        nullified = copy.deepcopy(sample_report)
        nullified[key] = None
        with pytest.raises(ValueError):
            repository.compute_input_hash(nullified)

        missing = copy.deepcopy(sample_report)
        del missing[key]
        with pytest.raises(ValueError):
            repository.compute_input_hash(missing)

    empty_params = copy.deepcopy(sample_report)
    empty_params["params"] = {}
    with pytest.raises(ValueError):
        repository.compute_input_hash(empty_params)


def test_save_calc_fingerprint_isolates_provenance(session, sample_report):
    """Одинаковый вход с разным fingerprint методики — разные записи."""
    report = _report_without_sources(sample_report)
    report["calc_id"] = "00000000-0000-4000-8000-000000000003"
    first = repository.save_calc(report, session=session, fingerprint="baseline:aaa")
    session.commit()

    same = repository.save_calc(report, session=session, fingerprint="baseline:aaa")
    assert same == first

    other_report = copy.deepcopy(report)
    other_report["calc_id"] = "00000000-0000-4000-8000-000000000004"
    other = repository.save_calc(other_report, session=session, fingerprint="baseline:bbb")
    session.commit()

    assert other != first
    assert session.query(models.CalcResult).count() == 2


# ------------------------- статус и политика failed -------------------------

def test_save_calc_failed_then_ok_updates_row(session, sample_report):
    """Запись ``failed`` обновляется результатом ``ok`` с тем же calc_id."""
    failed = copy.deepcopy(sample_report)
    failed["status"] = "failed"
    failed["status_reason"] = "нет данных"
    first = repository.save_calc(failed, session=session)
    session.commit()

    ok = copy.deepcopy(sample_report)
    ok["status"] = "ok"
    ok["status_reason"] = None
    ok["calc_id"] = "00000000-0000-4000-8000-000000000002"
    second = repository.save_calc(ok, session=session)
    session.commit()

    assert second == first
    stored = repository.get_calc(first, session=session)
    assert stored["status"] == "ok"
    assert stored["status_reason"] is None
    assert stored["report"]["status"] == "ok"
    assert session.query(models.CalcResult).count() == 1


def test_save_calc_partial_overrides_failed(session, sample_report):
    """``partial`` тоже перекрывает ``failed``."""
    failed = copy.deepcopy(sample_report)
    failed["status"] = "failed"
    first = repository.save_calc(failed, session=session)
    session.commit()

    partial = copy.deepcopy(sample_report)
    partial["status"] = "partial"
    partial["status_reason"] = "неполные данные"
    assert repository.save_calc(partial, session=session) == first
    session.commit()

    stored = repository.get_calc(first, session=session)
    assert stored["status"] == "partial"
    assert stored["status_reason"] == "неполные данные"


def test_save_calc_partial_then_ok_updates_row(session, sample_report):
    """``partial`` перекрывается более поздним ``ok`` с тем же calc_id."""
    partial = copy.deepcopy(sample_report)
    partial["status"] = "partial"
    partial["status_reason"] = "неполные данные"
    first = repository.save_calc(partial, session=session)
    session.commit()

    ok = copy.deepcopy(sample_report)
    ok["status"] = "ok"
    ok["status_reason"] = None
    ok["calc_id"] = "00000000-0000-4000-8000-000000000003"
    assert repository.save_calc(ok, session=session) == first
    session.commit()

    stored = repository.get_calc(first, session=session)
    assert stored["status"] == "ok"
    assert stored["status_reason"] is None
    assert stored["report"]["status"] == "ok"
    assert session.query(models.CalcResult).count() == 1


def test_save_calc_keeps_partial_on_failed_repeat(session, sample_report):
    """``failed`` не понижает уже сохранённый ``partial``."""
    partial = copy.deepcopy(sample_report)
    partial["status"] = "partial"
    partial["status_reason"] = "неполные данные"
    calc_id = repository.save_calc(partial, session=session)
    session.commit()

    failed = copy.deepcopy(sample_report)
    failed["status"] = "failed"
    failed["status_reason"] = "сбой повторного расчёта"
    assert repository.save_calc(failed, session=session) == calc_id
    session.commit()

    stored = repository.get_calc(calc_id, session=session)
    assert stored["status"] == "partial"
    assert stored["status_reason"] == "неполные данные"


def test_save_calc_keeps_ok_on_failed_repeat(session, sample_report):
    """Успешный расчёт не перезаписывается повтором со статусом ``failed``."""
    ok = copy.deepcopy(sample_report)
    ok["status"] = "ok"
    ok["status_reason"] = None
    ok_id = repository.save_calc(ok, session=session)
    session.commit()

    failed = copy.deepcopy(sample_report)
    failed["status"] = "failed"
    failed["status_reason"] = "сбой повторного расчёта"
    assert repository.save_calc(failed, session=session) == ok_id
    session.commit()

    stored = repository.get_calc(ok_id, session=session)
    assert stored["status"] == "ok"
    assert stored["status_reason"] is None
    assert session.query(models.CalcResult).count() == 1


def test_save_calc_status_validation(session, sample_report):
    """Допустимы ok|partial|failed, ``None`` -> failed, иное -> ValueError."""
    invalid = copy.deepcopy(sample_report)
    invalid["status"] = "broken"
    with pytest.raises(ValueError):
        repository.save_calc(invalid, session=session)
    assert session.query(models.CalcResult).count() == 0

    no_status = copy.deepcopy(sample_report)
    no_status["status"] = None
    calc_id = repository.save_calc(no_status, session=session)
    session.commit()
    assert repository.get_calc(calc_id, session=session)["status"] == "failed"


def test_created_at_is_naive_utc(session, sample_report):
    """``created_at`` хранится как naive UTC (без tzinfo)."""
    calc_id = repository.save_calc(sample_report, session=session)
    session.commit()

    created_at = repository.get_calc(calc_id, session=session)["created_at"]
    assert created_at.tzinfo is None
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    assert abs((now - created_at).total_seconds()) < 300


# ------------------------------ уникальность ------------------------------

def test_baseline_unique_constraint(session):
    """Уникальность baseline(aoi_id, pool, year_start) соблюдается."""
    session.add(models.Aoi(aoi_id="RU_TVER_01", name="Тверская", area_ha=100.0))
    session.add(
        models.Baseline(
            aoi_id="RU_TVER_01",
            pool="AGB",
            year_start=2019,
            year_end=2020,
            stock_start_tc_ha=1.0,
            stock_end_tc_ha=1.2,
            rate_tc_ha_yr=0.2,
        )
    )
    session.commit()

    session.add(
        models.Baseline(
            aoi_id="RU_TVER_01",
            pool="AGB",
            year_start=2019,
            year_end=2021,
            stock_start_tc_ha=1.0,
            stock_end_tc_ha=1.4,
            rate_tc_ha_yr=0.2,
        )
    )
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()


def test_catalog_unique_relative_path(session):
    """Уникальность catalog(relative_path) соблюдается."""
    session.add(models.Catalog(relative_path="A/f.tif", sha256="a" * 64, size_bytes=1))
    session.commit()

    session.add(models.Catalog(relative_path="A/f.tif", sha256="b" * 64, size_bytes=2))
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()


# ------------------------- загрузка из БД -------------------------

def test_upsert_and_load_parameters(session):
    """Параметры: upsert источников и значений, чтение из БД."""
    repository.upsert_sources(
        [
            {
                "source_id": "IPCC_GENERIC_2006",
                "product": "IPCC 2006",
                "version": "2006",
                "kind": "методика",
                "primary_url": "https://example.org/ipcc",
                "limitations": "общие значения",
            }
        ],
        session=session,
    )
    repository.upsert_parameters(
        [
            {"parameter": "CO2_per_C", "value": "44/12", "unit": "т CO2/т C",
             "kind": "отношение", "source_id": "IPCC_GENERIC_2006"},
            {"parameter": "BUF", "value": "0.15", "unit": "доля",
             "kind": "правило", "source_id": None},
        ],
        session=session,
    )
    session.commit()

    params = repository.load_parameters(session=session)
    assert params["CO2_per_C"] == "44/12"
    assert params["BUF"] == "0.15"

    # Повторный upsert не плодит строк и обновляет значение.
    repository.upsert_parameters(
        [{"parameter": "BUF", "value": "0.20", "unit": "доля",
          "kind": "правило", "source_id": None}],
        session=session,
    )
    session.commit()
    assert repository.load_parameters(session=session)["BUF"] == "0.20"
    assert session.query(models.Parameter).count() == 2


def test_upsert_catalog_and_load_baseline(session):
    """Каталог: upsert по relative_path; базовая линия читается из БД."""
    repository.upsert_aoi(
        [{"aoi_id": "RU_TVER_01", "name": "Тверская", "area_ha": 100.0}],
        session=session,
    )
    repository.upsert_baseline(
        [
            {
                "aoi_id": "RU_TVER_01",
                "pool": "AGB",
                "year_start": 2019,
                "year_end": 2020,
                "stock_start_tc_ha": 85.13,
                "stock_end_tc_ha": 85.47,
                "rate_tc_ha_yr": 0.34,
                "reference_mean_start_year": 2015,
                "reference_mean_start_tc_ha": 83.75,
                "reference_mean_end_year": 2019,
                "reference_mean_end_tc_ha": 85.13,
            }
        ],
        session=session,
    )
    repository.upsert_catalog(
        [
            {"relative_path": "RU_TVER_01/CCI_Biomass_2015.tif",
             "aoi_id": "RU_TVER_01", "source_ids": ["CCI_V7"],
             "product_version": "7.0", "observation_or_scenario_period": "2015",
             "sha256": "c" * 64, "size_bytes": 10274},
        ],
        session=session,
    )
    session.commit()

    rows = repository.load_baseline(session=session)
    assert len(rows) == 1
    row = rows[0]
    assert row["aoi_id"] == "RU_TVER_01"
    assert row["reference_mean_start_year"] == 2015
    assert row["reference_mean_start_tc_ha"] == 83.75
    assert row["reference_mean_end_year"] == 2019
    assert row["reference_mean_end_tc_ha"] == 85.13

    filtered = repository.load_baseline(session=session, aoi_id="RU_MORDOVIA_03")
    assert filtered == []

    # Повторный upsert каталога обновляет запись, а не дублирует её.
    repository.upsert_catalog(
        [{"relative_path": "RU_TVER_01/CCI_Biomass_2015.tif",
          "size_bytes": 20480}],
        session=session,
    )
    session.commit()
    assert session.query(models.Catalog).count() == 1
    assert session.query(models.Catalog).one().size_bytes == 20480


def test_upsert_json_lists_roundtrip(session):
    """JSON-поле ``source_ids`` сохраняется списком; ``primary_url`` — строкой."""
    repository.upsert_sources(
        [{"source_id": "ESA_CCI", "primary_url": "https://a.example"}],
        session=session,
    )
    repository.upsert_catalog(
        [{"relative_path": "RU_TVER_01/CCI.tif", "source_ids": ["ESA_CCI", "S2"]}],
        session=session,
    )
    session.commit()

    source = session.query(models.Source).one()
    catalog = session.query(models.Catalog).one()
    assert source.primary_url == "https://a.example"
    assert json.loads(catalog.source_ids) == ["ESA_CCI", "S2"]

    # Обновление через upsert заменяет значение целиком.
    repository.upsert_sources(
        [{"source_id": "ESA_CCI", "primary_url": "https://c.example"}], session=session
    )
    repository.upsert_catalog(
        [{"relative_path": "RU_TVER_01/CCI.tif", "source_ids": ["S2"]}], session=session
    )
    session.commit()
    # Сессия создана с expire_on_commit=False — сбрасываем кэш вручную.
    session.expire_all()

    assert session.query(models.Source).one().primary_url == "https://c.example"
    assert json.loads(session.query(models.Catalog).one().source_ids) == ["S2"]


def test_upsert_rejects_rows_with_different_keys(session):
    """Строки одного upsert обязаны иметь одинаковый набор ключей."""
    with pytest.raises(ValueError):
        repository.upsert_parameters(
            [{"parameter": "A", "value": "1"}, {"parameter": "B"}], session=session
        )
    assert session.query(models.Parameter).count() == 0


# ------------------------------ сессия ------------------------------

def test_get_database_url_from_env(monkeypatch):
    """URL БД берётся из окружения, а по умолчанию — рантайм-файл var/app.db."""
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    assert get_database_url() == "sqlite:///:memory:"

    monkeypatch.delenv("DATABASE_URL")
    default = get_database_url().replace("\\", "/")
    assert default.startswith("sqlite:///")
    assert default.endswith("/var/app.db")
    # Каталог данных проекта не используется под БД.
    assert "/app/data/" not in default
    assert not (REPO_ROOT / "app" / "data" / "app.db").exists()


@pytest.mark.parametrize(
    "url",
    [
        "sqlite://",
        "sqlite:///:memory:",
        "sqlite+pysqlite://",
        "sqlite+pysqlite:///:memory:",
    ],
)
def test_is_memory_url_true(url):
    """Все in-memory формы SQLite (включая ``sqlite+pysqlite``) распознаются."""
    assert is_memory_url(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "sqlite:///var/app.db",
        "sqlite+pysqlite:///var/app.db",
        "postgresql://user@localhost/db",
        "sqlite:",  # не парсится make_url — не in-memory и не файл
    ],
)
def test_is_memory_url_false(url):
    """Файловые, не-SQLite и некорректные URL не считаются in-memory."""
    assert is_memory_url(url) is False


@pytest.mark.parametrize(
    "url", ["sqlite://", "sqlite:///:memory:", "sqlite+pysqlite:///:memory:"]
)
def test_make_engine_memory_supports_both_forms(url):
    """In-memory формы дают рабочий движок с общей базой (StaticPool)."""
    eng = make_engine(url)
    try:
        Base.metadata.create_all(eng)
        assert "calc" in inspect(eng).get_table_names()

        factory = make_session_factory(eng)
        with factory() as first, factory() as second:
            first.add(models.Aoi(aoi_id="A1"))
            first.commit()
            assert second.query(models.Aoi).count() == 1
    finally:
        eng.dispose()


def test_make_engine_creates_parent_dir_lazily(tmp_path):
    """Каталог файловой БД создаётся только при создании движка."""
    db_path = tmp_path / "var" / "app.db"
    assert not db_path.parent.exists()

    eng = make_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        assert db_path.parent.is_dir()
    finally:
        eng.dispose()


def test_readonly_operations_do_not_commit(tmp_path, monkeypatch, sample_report):
    """Чтение через движок по умолчанию не коммитит, запись — коммитит."""
    db_path = tmp_path / "ro.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path.as_posix()}")
    reset_default_engine()
    Base.metadata.create_all(get_default_engine())

    commits: list = []

    def _on_commit(_conn) -> None:
        commits.append(_conn)

    event.listen(Engine, "commit", _on_commit)
    try:
        assert repository.load_parameters() == {}
        assert repository.load_baseline() == []
        assert commits == []

        repository.save_calc(sample_report)
        assert commits
    finally:
        event.remove(Engine, "commit", _on_commit)
        reset_default_engine()


# ------------------------------ retention ------------------------------


def test_prune_history_keeps_active_jobs_and_recent_rows(session, sample_report):
    """Retention удаляет старые ok/failed и calc, не трогая queued/running."""
    session.execute(text("PRAGMA foreign_keys=ON"))
    old = models.utcnow() - timedelta(days=40)
    recent = models.utcnow() - timedelta(days=1)
    session.add(models.Source(source_id="CCI_V7", product="ESA CCI Biomass"))
    session.flush()
    session.add(
        models.DataFragment(
            source_id="CCI_V7",
            role="AGB",
            tile_key="N60E030",
            request_hash="old",
            status="ok",
            license_accepted=True,
            created_at=old,
        )
    )
    session.add(
        models.DataFragment(
            source_id="CCI_V7",
            role="AGB",
            tile_key="N60E031",
            request_hash="new",
            status="ok",
            license_accepted=True,
            created_at=recent,
        )
    )

    for job_id, status, created in (
        ("job-ok", "ok", old),
        ("job-failed", "failed", old),
        ("job-queued", "queued", old),
        ("job-running", "running", old),
        ("job-new", "ok", recent),
    ):
        session.add(
            models.Job(
                job_id=job_id,
                status=status,
                request_json="{}",
                created_at=created,
            )
        )
    session.commit()

    old_calc = repository.save_calc(sample_report, session=session)
    session.commit()
    session.execute(
        models.Calc.__table__.update()
        .where(models.Calc.calc_id == old_calc)
        .values(created_at=old)
    )
    session.commit()

    # Другой вход -> другой input_hash -> отдельный (свежий) расчёт.
    recent_report = copy.deepcopy(sample_report)
    recent_report["calc_id"] = "00000000-0000-4000-8000-0000000000aa"
    recent_report["input"]["year_start"] = 2020
    recent_calc = repository.save_calc(recent_report, session=session)
    session.commit()

    result = repository.prune_history(30, session=session)
    session.commit()

    assert result == {"jobs": 2, "calcs": 1, "fragments": 1}
    remaining = {row.job_id for row in session.query(models.Job).all()}
    assert remaining == {"job-queued", "job-running", "job-new"}
    assert repository.get_calc(old_calc, session=session) is None
    assert repository.get_calc(recent_calc, session=session) is not None
    remaining_fragments = {
        row.request_hash for row in session.query(models.DataFragment).all()
    }
    assert remaining_fragments == {"new"}
    # Дочерние строки удалённого расчёта ушли каскадом.
    assert (
        session.query(models.CalcStock)
        .filter(models.CalcStock.calc_id == old_calc)
        .count()
        == 0
    )


def test_prune_history_rejects_non_positive_days(session):
    """Некорректная глубина хранения — ``ValueError``."""
    with pytest.raises(ValueError):
        repository.prune_history(0, session=session)


def test_history_retention_days_zero_disables(monkeypatch):
    """``HISTORY_RETENTION_DAYS=0`` отключает retention, а не даёт 30."""
    from app.core import settings

    monkeypatch.setenv("HISTORY_RETENTION_DAYS", "0")
    assert settings.history_retention_days() == 0
    monkeypatch.delenv("HISTORY_RETENTION_DAYS", raising=False)
    assert settings.history_retention_days() == settings.DEFAULT_HISTORY_RETENTION_DAYS
    monkeypatch.setenv("HISTORY_RETENTION_DAYS", "-5")
    assert settings.history_retention_days() == settings.DEFAULT_HISTORY_RETENTION_DAYS


def test_retention_startup_skips_when_disabled(monkeypatch):
    """При дневном значении 0 старт не вызывает prune_history."""
    from app.api import main as api_main
    from app.core import settings

    monkeypatch.setattr(settings, "history_retention_days", lambda: 0)
    calls: list[int] = []
    monkeypatch.setattr(
        api_main.repository, "prune_history", lambda days: calls.append(days)
    )
    api_main._prune_history_on_start()
    assert calls == []


def test_prune_script_requires_migrations(tmp_path, monkeypatch):
    """Скрипт на пустой БД не создаёт таблиц и требует ``alembic upgrade head``."""
    from scripts import prune_history as script

    db_path = tmp_path / "empty.db"
    url = f"sqlite:///{db_path.as_posix()}"
    monkeypatch.setenv("DATABASE_URL", url)
    reset_default_engine()
    try:
        code = script.main(["--days", "1", "--database-url", url])
        assert code == 2
        assert inspect(get_default_engine()).get_table_names() == []
    finally:
        reset_default_engine()


def test_load_reference_script_does_not_create_tables(tmp_path, monkeypatch):
    """Импорт справочников не создаёт схему в обход Alembic."""
    from scripts import load_reference_data as script

    db_path = tmp_path / "empty.db"
    url = f"sqlite:///{db_path.as_posix()}"
    monkeypatch.setenv("DATABASE_URL", url)
    reset_default_engine()
    try:
        code = script.main(
            [
                "--database-url",
                url,
                "--data-dir",
                str(tmp_path / "missing-data"),
            ]
        )
        assert code == 2
        assert inspect(get_default_engine()).get_table_names() == []
    finally:
        reset_default_engine()

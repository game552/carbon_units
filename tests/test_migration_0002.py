"""Тесты миграции ``0002``: схема, перенос ``report_json`` и откат.

Работают на временных файлах SQLite:
- если есть бэкап ``var/app.db.bak-20261120-112414`` — проверяем реальный
  перенос двух расчётов в нормализованные таблицы;
- иначе — синтетическая БД ``0001`` с отчётом из фикстур.

Боевая БД (``var/app.db``) не трогается.
"""

from __future__ import annotations

import copy
import json
import shutil
import sqlite3
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect

from app.db.base import Base

REPO_ROOT = Path(__file__).resolve().parents[1]
ALEMBIC_INI = REPO_ROOT / "alembic.ini"
BACKUP_DB = REPO_ROOT / "var" / "app.db.bak-20261120-112414"
SAMPLE_REPORT = Path(__file__).resolve().parent / "fixtures" / "sample_report.json"

# Дочерние таблицы, которые обязаны заполниться из непустого отчёта.
CHILD_TABLES = (
    "calc_stock",
    "calc_stock_by_aoi",
    "calc_yearly",
    "calc_units",
    "calc_uncertainty",
    "calc_change",
    "calc_source",
    "calc_input_aoi",
)


def _alembic_config(url: str) -> Config:
    """Конфиг Alembic с явным script_location и URL временной БД."""
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def _url(path: Path) -> str:
    return f"sqlite:///{path.as_posix()}"


def _scalar(db_path: Path, sql: str, params: tuple = ()) -> int:
    conn = sqlite3.connect(db_path)
    try:
        return int(conn.execute(sql, params).fetchone()[0])
    finally:
        conn.close()


def _value(db_path: Path, sql: str, params: tuple = ()) -> object:
    """Первое значение запроса без приведения типа (например, ``typeof``)."""
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(sql, params).fetchone()[0]
    finally:
        conn.close()


def _make_synthetic_0001_with(db_path: Path, reports: list[dict]) -> None:
    """Синтетическая БД ``0001`` с произвольным набором отчётов (3+ строк)."""
    command.upgrade(_alembic_config(_url(db_path)), "0001")
    conn = sqlite3.connect(db_path)
    try:
        for index, report in enumerate(reports):
            conn.execute(
                "INSERT INTO calc_results "
                "(calc_id, status, status_reason, input_hash, report_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, datetime('now'))",
                (
                    report["calc_id"],
                    report.get("status") or "failed",
                    report.get("status_reason"),
                    f"{index + 1:064x}",
                    json.dumps(report, ensure_ascii=False),
                ),
            )
        conn.commit()
    finally:
        conn.close()


def _make_synthetic_0001(db_path: Path) -> None:
    """Синтетическая БД уровня ``0001`` с отчётом из фикстур."""
    command.upgrade(_alembic_config(_url(db_path)), "0001")
    report = json.loads(SAMPLE_REPORT.read_text(encoding="utf-8"))
    second = json.loads(json.dumps(report))
    second["calc_id"] = "00000000-0000-4000-8000-0000000000aa"
    second["status"] = "partial"
    second["status_reason"] = "неполные данные"

    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO calc_results "
            "(calc_id, status, status_reason, input_hash, report_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, datetime('now'))",
            (
                report["calc_id"],
                report["status"],
                report["status_reason"],
                "a" * 64,
                json.dumps(report, ensure_ascii=False),
            ),
        )
        conn.execute(
            "INSERT INTO calc_results "
            "(calc_id, status, status_reason, input_hash, report_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, datetime('now'))",
            (
                second["calc_id"],
                second["status"],
                second["status_reason"],
                "b" * 64,
                json.dumps(second, ensure_ascii=False),
            ),
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture()
def legacy_db(tmp_path) -> tuple[Path, int]:
    """БД уровня ``0001``: копия бэкапа или синтетика; и ожидаемое число строк."""
    db_path = tmp_path / "mig.db"
    if BACKUP_DB.is_file():
        shutil.copyfile(BACKUP_DB, db_path)
        expected = _scalar(db_path, "SELECT count(*) FROM calc_results")
    else:
        _make_synthetic_0001(db_path)
        expected = 2
    return db_path, expected


def test_upgrade_migrates_legacy_reports(legacy_db):
    """``upgrade head`` переносит строки ``calc_results`` и заполняет детей."""
    db_path, expected = legacy_db
    assert expected > 0

    command.upgrade(_alembic_config(_url(db_path)), "head")

    assert _scalar(db_path, "SELECT count(*) FROM calc") == expected
    # Все обязательные поля заголовка заполнены из report_json.
    assert (
        _scalar(
            db_path,
            "SELECT count(*) FROM calc "
            "WHERE schema_version IS NULL OR area_ha IS NULL "
            "OR year_start IS NULL OR year_end IS NULL",
        )
        == 0
    )
    assert _scalar(db_path, "SELECT count(*) FROM calc WHERE normalized_at IS NULL") == 0

    for table in CHILD_TABLES:
        assert _scalar(db_path, f"SELECT count(*) FROM {table}") > 0, table


def test_upgrade_materializes_all_rows(tmp_path):
    """Материализация: 4 расчёта переносятся целиком, приватные годы — int."""
    db_path = tmp_path / "many.db"
    base = json.loads(SAMPLE_REPORT.read_text(encoding="utf-8"))
    reports: list[dict] = []
    for index in range(4):
        report = json.loads(json.dumps(base))
        report["calc_id"] = f"00000000-0000-4000-8000-00000000030{index}"
        report["input"]["year_start"] = 2019 + index
        report["input"]["year_end"] = 2022 + index
        # Приватные годы строками: миграция обязана привести их к int.
        report["dates"] = {
            "computed_at": f"2026-11-1{index}T12:00:00Z",
            "history_start_year": "2015",
            "history_end_year": "2019",
            "scenario_end_year": "2024",
        }
        reports.append(report)
    _make_synthetic_0001_with(db_path, reports)

    command.upgrade(_alembic_config(_url(db_path)), "head")

    assert _scalar(db_path, "SELECT count(*) FROM calc") == len(reports)
    # Каждая строка получила свои дочерние данные (курсор материализован).
    for report in reports:
        cid = report["calc_id"]
        assert (
            _scalar(
                db_path,
                "SELECT count(*) FROM calc_yearly WHERE calc_id=?",
                (cid,),
            )
            == len(report["yearly"]["points"])
        )
        assert (
            _scalar(
                db_path,
                "SELECT count(*) FROM calc_stock_by_aoi WHERE calc_id=?",
                (cid,),
            )
            == len(report["stock"]["by_aoi"])
        )
        assert (
            _scalar(
                db_path,
                "SELECT count(*) FROM calc_change WHERE calc_id=?",
                (cid,),
            )
            == len(report["changes_geojson"]["features"])
        )
        assert (
            _value(
                db_path,
                "SELECT typeof(scenario_end_year) FROM calc WHERE calc_id=?",
                (cid,),
            )
            == "integer"
        )
        assert (
            _scalar(
                db_path,
                "SELECT scenario_end_year FROM calc WHERE calc_id=?",
                (cid,),
            )
            == 2024
        )


def test_upgrade_skips_duplicate_aoi_and_yearly(tmp_path):
    """Дубли ``aoi_id``/``year`` в отчёте не ломают перенос; побеждает первое."""
    db_path = tmp_path / "dups.db"
    report = json.loads(SAMPLE_REPORT.read_text(encoding="utf-8"))
    report["calc_id"] = "00000000-0000-4000-8000-0000000002aa"

    duplicate_aoi = copy.deepcopy(report["stock"]["by_aoi"][0])
    duplicate_aoi["current_tc_ha"] = 1.0  # маркер: не должен перезаписать первое
    report["stock"]["by_aoi"].append(duplicate_aoi)

    duplicate_year = copy.deepcopy(report["yearly"]["points"][0])
    duplicate_year["stock_tc_ha"] = 1.0
    report["yearly"]["points"].append(duplicate_year)

    _make_synthetic_0001_with(db_path, [report])

    command.upgrade(_alembic_config(_url(db_path)), "head")

    assert _scalar(db_path, "SELECT count(*) FROM calc_stock_by_aoi") == 1
    assert (
        _scalar(db_path, "SELECT count(*) FROM calc_yearly")
        == len(report["yearly"]["points"]) - 1
    )
    assert _value(
        db_path, "SELECT current_tc_ha FROM calc_stock_by_aoi"
    ) == pytest.approx(report["stock"]["by_aoi"][0]["current_tc_ha"])
    assert _value(
        db_path, "SELECT stock_tc_ha FROM calc_yearly WHERE year=?",
        (report["yearly"]["points"][0]["year"],),
    ) == pytest.approx(report["yearly"]["points"][0]["stock_tc_ha"])


def test_upgrade_tolerates_broken_report_json(tmp_path):
    """Битый ``report_json`` не валит миграцию: шапка заполняется дефолтами."""
    db_path = tmp_path / "broken.db"
    report = json.loads(SAMPLE_REPORT.read_text(encoding="utf-8"))
    _make_synthetic_0001_with(db_path, [report])

    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "UPDATE calc_results SET report_json=? WHERE calc_id=?",
            ("{это не json", report["calc_id"]),
        )
        conn.commit()
    finally:
        conn.close()

    command.upgrade(_alembic_config(_url(db_path)), "head")

    assert _scalar(db_path, "SELECT count(*) FROM calc") == 1
    assert _value(db_path, "SELECT schema_version FROM calc") == "1.0"
    assert _scalar(db_path, "SELECT year_start FROM calc") == 0
    assert _scalar(db_path, "SELECT count(*) FROM calc_yearly") == 0
    assert _scalar(db_path, "SELECT count(*) FROM calc WHERE normalized_at IS NULL") == 0


def test_upgrade_tolerates_garbage_in_valid_json(tmp_path):
    """Валидный JSON с мусором (нечисловая area_ha, фича не-dict) не валит перенос."""
    db_path = tmp_path / "garbage.db"
    report = json.loads(SAMPLE_REPORT.read_text(encoding="utf-8"))
    report["calc_id"] = "00000000-0000-4000-8000-0000000002bb"
    report["input"]["area_ha"] = "не число"
    report["yearly"]["cumulative_delta_tc_ha"] = "abc"
    report["changes_geojson"]["features"].append("не объект")
    report["changes_geojson"]["features"].append({"properties": "не объект"})
    report["sources"] = ["не объект", *report["sources"]]
    _make_synthetic_0001_with(db_path, [report])

    command.upgrade(_alembic_config(_url(db_path)), "head")

    assert _scalar(db_path, "SELECT count(*) FROM calc") == 1
    # Нечисловая площадь заменяется безопасным нулём.
    assert _value(db_path, "SELECT area_ha FROM calc") == 0.0
    # Не-объект-фича пропущена; фича с не-объект-свойствами вставлена пустой.
    assert _scalar(db_path, "SELECT count(*) FROM calc_change") == len(
        report["changes_geojson"]["features"]
    ) - 1
    # Не-объект-источник пропущен, настоящий источник на месте.
    assert _scalar(db_path, "SELECT count(*) FROM calc_source") == 4


def test_upgrade_downgrade_clean_db(tmp_path):
    """На чистой БД ``upgrade head`` и ``downgrade base`` проходят без ошибок."""
    db_path = tmp_path / "clean.db"
    url = _url(db_path)
    cfg = _alembic_config(url)

    command.upgrade(cfg, "head")
    engine = create_engine(url)
    try:
        names = set(inspect(engine).get_table_names())
    finally:
        engine.dispose()
    assert "calc" in names
    assert "reference_import" in names
    assert "calc_yearly" in names

    command.downgrade(cfg, "base")
    engine = create_engine(url)
    try:
        names = set(inspect(engine).get_table_names())
    finally:
        engine.dispose()
    # Остаётся только служебная таблица Alembic.
    assert "calc" not in names
    assert "calc_results" not in names
    assert "reference_import" not in names


def test_migrated_schema_matches_models(legacy_db):
    """После переноса схемы нет дрейфа относительно моделей."""
    db_path, _ = legacy_db
    command.upgrade(_alembic_config(_url(db_path)), "head")

    engine = create_engine(_url(db_path))
    try:
        with engine.connect() as conn:
            context = MigrationContext.configure(conn, opts={"compare_type": True})
            diffs = compare_metadata(context, Base.metadata)
    finally:
        engine.dispose()

    assert diffs == []

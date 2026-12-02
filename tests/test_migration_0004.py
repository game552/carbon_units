"""Тесты миграции ``0004`` (таблица ``job``): upgrade/downgrade.

Работают на временном файле SQLite; боевая БД не трогается.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

REPO_ROOT = Path(__file__).resolve().parents[1]
ALEMBIC_INI = REPO_ROOT / "alembic.ini"


def _alembic_config(url: str) -> Config:
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def _url(path: Path) -> str:
    return f"sqlite:///{path.as_posix()}"


def _tables(db_path: Path) -> set[str]:
    engine = create_engine(_url(db_path))
    try:
        return set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def _column_names(db_path: Path, table: str) -> set[str]:
    engine = create_engine(_url(db_path))
    try:
        return {column["name"] for column in inspect(engine).get_columns(table)}
    finally:
        engine.dispose()


def test_upgrade_creates_job(tmp_path):
    """``upgrade head`` создаёт таблицу ``job`` со всеми колонками модели."""
    db_path = tmp_path / "up.db"
    command.upgrade(_alembic_config(_url(db_path)), "head")

    assert "job" in _tables(db_path)
    columns = _column_names(db_path, "job")
    assert {
        "job_id",
        "status",
        "request_json",
        "calc_id",
        "error",
        "created_at",
        "started_at",
        "finished_at",
    } <= columns


def test_upgrade_downgrade_upgrade_roundtrip(tmp_path):
    """``upgrade head -> downgrade 0003 -> upgrade head`` без ошибок."""
    db_path = tmp_path / "roundtrip.db"
    cfg = _alembic_config(_url(db_path))

    command.upgrade(cfg, "head")
    assert "job" in _tables(db_path)

    command.downgrade(cfg, "0003")
    assert "job" not in _tables(db_path)
    # Схема 0003 не тронута.
    assert "data_fragment" in _tables(db_path)

    command.upgrade(cfg, "head")
    assert "job" in _tables(db_path)


def test_primary_key_and_default_status(tmp_path):
    """``job_id`` — PK: дубль отвергается; ``created_at`` заполняется сам."""
    db_path = tmp_path / "pk.db"
    command.upgrade(_alembic_config(_url(db_path)), "head")

    conn = sqlite3.connect(db_path)
    try:
        insert_sql = (
            "INSERT INTO job (job_id, status, request_json) "
            "VALUES ('job-1', 'queued', '{}')"
        )
        conn.execute(insert_sql)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert_sql)
        created_at = conn.execute(
            "SELECT created_at FROM job WHERE job_id = 'job-1'"
        ).fetchone()
        assert created_at[0] is not None
        conn.commit()
    finally:
        conn.close()

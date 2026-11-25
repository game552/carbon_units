"""Тесты миграции ``0003`` (таблица ``data_fragment``): upgrade/downgrade.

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


def test_upgrade_creates_data_fragment(tmp_path):
    """``upgrade head`` создаёт таблицу и все колонки модели."""
    db_path = tmp_path / "up.db"
    command.upgrade(_alembic_config(_url(db_path)), "head")

    assert "data_fragment" in _tables(db_path)
    columns = _column_names(db_path, "data_fragment")
    assert {
        "id",
        "source_id",
        "product",
        "role",
        "url",
        "tile_key",
        "bbox_west",
        "bbox_south",
        "bbox_east",
        "bbox_north",
        "crs",
        "resolution_m",
        "sha256",
        "size_bytes",
        "local_path",
        "status",
        "license_accepted",
        "request_hash",
        "created_at",
    } <= columns


def test_upgrade_downgrade_upgrade_roundtrip(tmp_path):
    """``upgrade head -> downgrade 0002 -> upgrade head`` без ошибок."""
    db_path = tmp_path / "roundtrip.db"
    cfg = _alembic_config(_url(db_path))

    command.upgrade(cfg, "head")
    assert "data_fragment" in _tables(db_path)

    command.downgrade(cfg, "0002")
    assert "data_fragment" not in _tables(db_path)
    # Схема 0002 не тронута.
    assert "calc" in _tables(db_path)

    command.upgrade(cfg, "head")
    assert "data_fragment" in _tables(db_path)


def test_unique_identity_key_enforced(tmp_path):
    """Уникальный ключ ``(source_id, tile_key, role, request_hash)`` работает."""
    db_path = tmp_path / "uniq.db"
    command.upgrade(_alembic_config(_url(db_path)), "head")

    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO sources (source_id, product) VALUES ('CCI_V7', 'CCI')"
        )
        insert_sql = (
            "INSERT INTO data_fragment "
            "(source_id, role, tile_key, status, license_accepted, request_hash) "
            "VALUES ('CCI_V7', 'AGB', 'N60E030', 'ok', 1, ?)"
        )
        conn.execute(insert_sql, ("a" * 64,))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert_sql, ("a" * 64,))
        # Другой request_hash — отдельная строка.
        conn.execute(insert_sql, ("b" * 64,))
        conn.commit()
    finally:
        conn.close()

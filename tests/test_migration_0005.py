"""Тесты миграции ``0005_drop_cache_manifest`` (S9).

Миграция удаляет устаревшую таблицу ``cache_manifest``; downgrade создаёт
пустую совместимую таблицу. Проверяются upgrade, downgrade и roundtrip на
временной in-memory SQLite.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.pool import StaticPool

REPO_ROOT = Path(__file__).resolve().parents[1]
ALEMBIC_INI = REPO_ROOT / "alembic.ini"


def _alembic_config():
    """Конфиг Alembic с явным script_location (не зависит от cwd)."""
    from alembic.config import Config

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    return cfg


@pytest.fixture()
def fresh_engine():
    """Пустая in-memory SQLite без предварительного create_all."""
    eng = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    try:
        yield eng
    finally:
        eng.dispose()


def _run(engine, action, revision: str) -> None:
    """Прогон миграции на переданном соединении."""
    cfg = _alembic_config()
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        action(cfg, revision)


def test_upgrade_head_drops_cache_manifest(fresh_engine):
    """После ``upgrade head`` таблицы ``cache_manifest`` нет, ``job`` есть."""
    from alembic import command

    _run(fresh_engine, command.upgrade, "head")

    names = set(inspect(fresh_engine).get_table_names())
    assert "cache_manifest" not in names
    assert "job" in names


def test_downgrade_to_0004_restores_cache_manifest(fresh_engine):
    """``downgrade 0004`` восстанавливает пустую таблицу ``cache_manifest``."""
    from alembic import command

    _run(fresh_engine, command.upgrade, "head")
    _run(fresh_engine, command.downgrade, "0004")

    names = set(inspect(fresh_engine).get_table_names())
    assert "cache_manifest" in names
    assert "job" in names
    columns = {col["name"] for col in inspect(fresh_engine).get_columns("cache_manifest")}
    assert columns == {"id", "source_id", "aoi_id", "version", "path", "sha256", "created_at"}


def test_upgrade_downgrade_roundtrip(fresh_engine):
    """Повторный upgrade после downgrade снова удаляет таблицу."""
    from alembic import command

    _run(fresh_engine, command.upgrade, "head")
    _run(fresh_engine, command.downgrade, "0004")
    _run(fresh_engine, command.upgrade, "head")

    names = set(inspect(fresh_engine).get_table_names())
    assert "cache_manifest" not in names
    assert "job" in names

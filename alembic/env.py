"""Окружение Alembic (срез S9).

Поддерживает два режима:
- обычный: движок создаётся по URL из ``DATABASE_URL``/дефолта;
- «через соединение»: тесты кладут готовое ``Connection`` в
  ``config.attributes["connection"]`` (in-memory SQLite).

Импорт моделей обязателен: он наполняет ``Base.metadata`` перед autogenerate.
"""

from __future__ import annotations

import sys
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import create_engine, pool

# Корень репозитория в sys.path — env.py не должен зависеть от cwd.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.db import models  # noqa: E402,F401  (наполняет метаданные)
from app.db.base import Base  # noqa: E402
from app.db.session import get_database_url  # noqa: E402

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def _database_url() -> str:
    """URL из конфига (если задан) или из окружения/дефолта."""
    configured = config.get_main_option("sqlalchemy.url")
    return configured or get_database_url()


def run_migrations_offline() -> None:
    """Генерация SQL без подключения к БД."""
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def _run(connection) -> None:
    """Прогон миграций на конкретном соединении."""
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Прогон миграций на движке или на переданном соединении."""
    connection = config.attributes.get("connection")
    if connection is not None:
        _run(connection)
        return

    engine = create_engine(_database_url(), poolclass=pool.NullPool)
    try:
        with engine.connect() as conn:
            _run(conn)
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()

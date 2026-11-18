"""Зависимости API: сессия SQLAlchemy для слоя персистентности (срез S10).

FastAPI-зависимость :func:`get_session` открывает сессию от фабрики по
умолчанию и коммитит её после успешной обработки запроса. В тестах
зависимость подменяется фабрикой поверх in-memory SQLite, поэтому боевая
БД (``var/app.db``) не создаётся.
"""

from __future__ import annotations

from collections.abc import Iterator

from sqlalchemy.orm import Session

from app.db.session import get_default_session_factory


def get_session() -> Iterator[Session]:
    """Сессия БД на время запроса: commit при успехе, rollback при ошибке."""
    session = get_default_session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

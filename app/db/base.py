"""Базовый класс декларативных моделей SQLAlchemy 2.0.

Модуль намеренно не импортирует сами модели: их подключают ``app.db.models``
и ``alembic/env.py``. Метаданные наполняются при импорте моделей, а не при
импорте этого модуля.
"""

from __future__ import annotations

from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Общая база метаданных для всех таблиц слоя персистентности."""

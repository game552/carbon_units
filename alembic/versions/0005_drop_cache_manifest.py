"""Удаление устаревшей таблицы ``cache_manifest`` (S9).

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-02

Таблица манифеста кеша не использовалась приложением и удалена из моделей.
Downgrade создаёт пустую совместимую таблицу, чтобы откат к ``0004`` был
рабочим. Совместимо с SQLite: только ``op.create_table``/``op.drop_table``/
``op.create_index``.
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# Идентификаторы ревизии.
revision: str = "0005"
down_revision: Union[str, None] = "0004"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Удаляет таблицу манифеста кеша."""
    op.drop_table("cache_manifest")


def downgrade() -> None:
    """Восстанавливает пустую таблицу ``cache_manifest`` (схема 0001)."""
    op.create_table(
        "cache_manifest",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("source_id", sa.String(length=64), nullable=True),
        sa.Column("aoi_id", sa.String(length=64), nullable=True),
        sa.Column("version", sa.String(length=64), nullable=True),
        sa.Column("path", sa.Text(), nullable=True),
        sa.Column("sha256", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index("ix_cache_manifest_source_id", "cache_manifest", ["source_id"])
    op.create_index("ix_cache_manifest_aoi_id", "cache_manifest", ["aoi_id"])

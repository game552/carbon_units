"""Провенанс скачанных фрагментов растров (E1).

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-25

Создаёт таблицу ``data_fragment`` с уникальным ключом
``(source_id, tile_key, role, request_hash)``: повторная материализация
фрагмента обновляет запись, а не плодит дубли. ``source_id`` ссылается на
справочник ``sources``.

Совместимо с SQLite: только ``op.create_table``/``op.drop_table`` и индексы.
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# Идентификаторы ревизии.
revision: str = "0003"
down_revision: Union[str, None] = "0002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Создаёт таблицу провенанса фрагментов."""
    op.create_table(
        "data_fragment",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "source_id",
            sa.String(length=64),
            sa.ForeignKey("sources.source_id"),
            nullable=False,
        ),
        sa.Column("product", sa.String(length=255), nullable=True),
        sa.Column("role", sa.String(length=64), nullable=False),
        sa.Column("url", sa.Text(), nullable=True),
        sa.Column("tile_key", sa.String(length=128), nullable=False),
        sa.Column("bbox_west", sa.Float(), nullable=True),
        sa.Column("bbox_south", sa.Float(), nullable=True),
        sa.Column("bbox_east", sa.Float(), nullable=True),
        sa.Column("bbox_north", sa.Float(), nullable=True),
        sa.Column("crs", sa.String(length=64), nullable=True),
        sa.Column("resolution_m", sa.Float(), nullable=True),
        sa.Column("sha256", sa.String(length=64), nullable=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("local_path", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("license_accepted", sa.Boolean(), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "source_id",
            "tile_key",
            "role",
            "request_hash",
            name="uq_data_fragment_identity",
        ),
        sqlite_autoincrement=True,
    )


def downgrade() -> None:
    """Удаляет таблицу провенанса фрагментов."""
    op.drop_table("data_fragment")

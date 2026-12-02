"""Асинхронные задания расчёта (E4).

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-02

Создаёт таблицу ``job``: очередь асинхронных расчётов. ``request_json`` —
исходное тело ``CalculateRequest``; воркер переводит задание из ``queued`` в
``running`` и затем в ``ok``/``failed``. Индексы по ``status`` (выборка
очереди) и ``created_at`` (сортировка списка).

Совместимо с SQLite: только ``op.create_table``/``op.create_index``/
``op.drop_table``.
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# Идентификаторы ревизии.
revision: str = "0004"
down_revision: Union[str, None] = "0003"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Создаёт таблицу заданий."""
    op.create_table(
        "job",
        sa.Column("job_id", sa.String(length=36), primary_key=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("request_json", sa.Text(), nullable=False),
        sa.Column("calc_id", sa.String(length=36), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_job_status", "job", ["status"])
    op.create_index("ix_job_created_at", "job", ["created_at"])


def downgrade() -> None:
    """Удаляет таблицу заданий."""
    op.drop_table("job")

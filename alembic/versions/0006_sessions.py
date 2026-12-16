"""Анонимные сессии: ``session_hash`` в ``calc`` и ``job``.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-16
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: Union[str, None] = "0005"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "calc",
        sa.Column("session_hash", sa.String(length=64), nullable=True),
    )
    op.create_index("ix_calc_session_hash", "calc", ["session_hash"], unique=False)
    op.add_column(
        "job",
        sa.Column("session_hash", sa.String(length=64), nullable=True),
    )
    op.create_index("ix_job_session_hash", "job", ["session_hash"], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("job") as batch:
        batch.drop_index("ix_job_session_hash")
        batch.drop_column("session_hash")
    with op.batch_alter_table("calc") as batch:
        batch.drop_index("ix_calc_session_hash")
        batch.drop_column("session_hash")

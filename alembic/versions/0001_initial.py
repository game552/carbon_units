"""Начальная схема слоя БД: aoi, sources, parameters, baseline, catalog,
calc_results, cache_manifest.

Revision ID: 0001
Revises:
Create Date: 2026-11-18

Совместимо с SQLite: только CREATE/DROP TABLE и CREATE/DROP INDEX.
Метки времени — naive UTC (``sa.DateTime()`` без timezone), как в моделях.
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# Идентификаторы ревизии.
revision: str = "0001"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "aoi",
        sa.Column("aoi_id", sa.String(length=64), primary_key=True),
        sa.Column("name", sa.String(length=255), nullable=True),
        sa.Column("area_ha", sa.Float(), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )

    op.create_table(
        "sources",
        sa.Column("source_id", sa.String(length=64), primary_key=True),
        sa.Column("product", sa.String(length=255), nullable=True),
        sa.Column("version", sa.String(length=64), nullable=True),
        sa.Column("kind", sa.String(length=64), nullable=True),
        sa.Column("urls", sa.Text(), nullable=True),
        sa.Column("limitations", sa.Text(), nullable=True),
    )

    op.create_table(
        "parameters",
        sa.Column("parameter", sa.String(length=64), primary_key=True),
        sa.Column("value", sa.Text(), nullable=False),
        sa.Column("unit", sa.String(length=128), nullable=True),
        sa.Column("kind", sa.String(length=128), nullable=True),
        sa.Column(
            "source_id",
            sa.String(length=64),
            sa.ForeignKey("sources.source_id"),
            nullable=True,
        ),
        sa.Column("locator", sa.Text(), nullable=True),
        sa.Column("applicability", sa.Text(), nullable=True),
    )

    op.create_table(
        "baseline",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("baseline_id", sa.String(length=64), nullable=True),
        sa.Column(
            "aoi_id",
            sa.String(length=64),
            sa.ForeignKey("aoi.aoi_id"),
            nullable=False,
        ),
        sa.Column("pool", sa.String(length=32), nullable=False),
        sa.Column("year_start", sa.Integer(), nullable=False),
        sa.Column("year_end", sa.Integer(), nullable=False),
        sa.Column("stock_start_tc_ha", sa.Float(), nullable=False),
        sa.Column("stock_end_tc_ha", sa.Float(), nullable=False),
        sa.Column("rate_tc_ha_yr", sa.Float(), nullable=False),
        sa.Column("hist_means_json", sa.Text(), nullable=True),
        sa.Column("kind", sa.String(length=128), nullable=True),
        sa.Column("source_start", sa.Text(), nullable=True),
        sa.Column("source_end", sa.Text(), nullable=True),
        sa.UniqueConstraint(
            "aoi_id", "pool", "year_start", name="uq_baseline_aoi_pool_year"
        ),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_baseline_aoi_id", "baseline", ["aoi_id"])
    op.create_index("ix_baseline_year_start", "baseline", ["year_start"])

    op.create_table(
        "catalog",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("relative_path", sa.Text(), nullable=False),
        sa.Column(
            "aoi_id",
            sa.String(length=64),
            sa.ForeignKey("aoi.aoi_id"),
            nullable=True,
        ),
        sa.Column("source_ids", sa.Text(), nullable=True),
        sa.Column("product_version", sa.String(length=64), nullable=True),
        sa.Column("period", sa.String(length=64), nullable=True),
        sa.Column("sha256", sa.String(length=64), nullable=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=True),
    )
    op.create_index(
        "ix_catalog_relative_path", "catalog", ["relative_path"], unique=True
    )
    op.create_index("ix_catalog_aoi_id", "catalog", ["aoi_id"])

    op.create_table(
        "calc_results",
        sa.Column("calc_id", sa.String(length=36), primary_key=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("status_reason", sa.Text(), nullable=True),
        sa.Column("input_hash", sa.String(length=64), nullable=False),
        sa.Column("report_json", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index("ix_calc_results_status", "calc_results", ["status"])
    op.create_index(
        "ix_calc_results_input_hash", "calc_results", ["input_hash"], unique=True
    )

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


def downgrade() -> None:
    op.drop_index("ix_cache_manifest_aoi_id", table_name="cache_manifest")
    op.drop_index("ix_cache_manifest_source_id", table_name="cache_manifest")
    op.drop_table("cache_manifest")

    op.drop_index("ix_calc_results_input_hash", table_name="calc_results")
    op.drop_index("ix_calc_results_status", table_name="calc_results")
    op.drop_table("calc_results")

    op.drop_index("ix_catalog_aoi_id", table_name="catalog")
    op.drop_index("ix_catalog_relative_path", table_name="catalog")
    op.drop_table("catalog")

    op.drop_index("ix_baseline_year_start", table_name="baseline")
    op.drop_index("ix_baseline_aoi_id", table_name="baseline")
    op.drop_table("baseline")

    op.drop_table("parameters")
    op.drop_table("sources")
    op.drop_table("aoi")

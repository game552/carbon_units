"""Нормализация расчётов и расширение справочников.

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-20

Что делает миграция:
- расширяет справочники ``aoi``/``sources``/``baseline``/``catalog``
  (новые колонки, удаление ``urls``/``hist_means_json``, переименование
  ``period`` -> ``observation_or_scenario_period``);
- переименовывает ``calc_results`` -> ``calc`` и добавляет денормализованные
  поля отчёта (``schema_version``, ``area_ha``, годы, накопленные величины...);
- создаёт дочерние таблицы ``calc_*`` (FK -> ``calc.calc_id`` с CASCADE) и
  ``reference_import``;
- переносит данные: читает ``report_json`` каждой строки и заполняет дочерние
  таблицы (идемпотентно: дочерние строки расчёта удаляются перед вставкой).

Совместимо с SQLite: только ``op.batch_alter_table``/``op.create_table``/
``op.execute``; JSON разбирается в Python через ``op.get_bind()``.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Sequence, Union

import sqlalchemy as sa
from alembic import op

# Идентификаторы ревизии.
revision: str = "0002"
down_revision: Union[str, None] = "0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# ------------------------------ JSON-хелперы ------------------------------


def _json_dumps(value: Any) -> str | None:
    """Канонический JSON в TEXT (``None`` остаётся ``None``)."""
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _json_loads(value: Any, default: Any = None) -> Any:
    """JSON из TEXT; пустое значение даёт ``default``."""
    if value is None or value == "":
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _naive_utc_now() -> datetime:
    """Текущее время naive UTC (как в моделях)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ------------------------- дочерние таблицы расчёта -------------------------
# Все ``calc_id`` — внешние ключи на ``calc.calc_id`` с ON DELETE CASCADE.


def _create_calc_children() -> None:
    """Создаёт дочерние таблицы нормализованного отчёта и их индексы."""
    op.create_table(
        "calc_stock",
        sa.Column(
            "calc_id",
            sa.String(length=36),
            sa.ForeignKey("calc.calc_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("current_tc_ha", sa.Float(), nullable=True),
        sa.Column("year", sa.Integer(), nullable=True),
        sa.Column("pool", sa.String(length=32), nullable=True),
        sa.Column("total_tc", sa.Float(), nullable=True),
        sa.Column("suitable_area_ha", sa.Float(), nullable=True),
        sa.Column("suitable_data_share", sa.Float(), nullable=True),
    )

    op.create_table(
        "calc_stock_by_aoi",
        sa.Column(
            "calc_id",
            sa.String(length=36),
            sa.ForeignKey("calc.calc_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("aoi_id", sa.String(length=64), primary_key=True),
        sa.Column("ordinal", sa.Integer(), nullable=True),
        sa.Column("current_tc_ha", sa.Float(), nullable=True),
        sa.Column("area_ha", sa.Float(), nullable=True),
        sa.Column("total_tc", sa.Float(), nullable=True),
    )
    op.create_index(
        "ix_calc_stock_by_aoi_aoi_id", "calc_stock_by_aoi", ["aoi_id"]
    )

    op.create_table(
        "calc_yearly",
        sa.Column(
            "calc_id",
            sa.String(length=36),
            sa.ForeignKey("calc.calc_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("year", sa.Integer(), primary_key=True),
        sa.Column("stock_tc_ha", sa.Float(), nullable=True),
        sa.Column("delta_tc_ha", sa.Float(), nullable=True),
        sa.Column("emissions_t_co2e", sa.Float(), nullable=True),
    )
    op.create_index("ix_calc_yearly_year", "calc_yearly", ["year"])

    op.create_table(
        "calc_units",
        sa.Column(
            "calc_id",
            sa.String(length=36),
            sa.ForeignKey("calc.calc_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("agb", sa.String(length=64), nullable=True),
        sa.Column("stock", sa.String(length=64), nullable=True),
        sa.Column("emissions", sa.String(length=64), nullable=True),
        sa.Column("area", sa.String(length=64), nullable=True),
        sa.Column("unit", sa.String(length=64), nullable=True),
        sa.Column("potential_units", sa.Integer(), nullable=True),
        sa.Column("buffer_t_co2e", sa.Float(), nullable=True),
        sa.Column("r_adj_t_co2e", sa.Float(), nullable=True),
        sa.Column("e_t_co2e_ha_yr", sa.Float(), nullable=True),
        sa.Column("delta_c_tc_total", sa.Float(), nullable=True),
        sa.Column("delta_c_tc_ha", sa.Float(), nullable=True),
        sa.Column("r_t_co2e", sa.Float(), nullable=True),
        sa.Column("h_t_co2e", sa.Float(), nullable=True),
        sa.Column("h_over_r", sa.Float(), nullable=True),
        sa.Column("unc_share", sa.Float(), nullable=True),
        sa.Column("v_low_rub", sa.Float(), nullable=True),
        sa.Column("v_base_rub", sa.Float(), nullable=True),
        sa.Column("v_high_rub", sa.Float(), nullable=True),
    )

    op.create_table(
        "calc_uncertainty",
        sa.Column(
            "calc_id",
            sa.String(length=36),
            sa.ForeignKey("calc.calc_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("lower", sa.Float(), nullable=True),
        sa.Column("upper", sa.Float(), nullable=True),
        sa.Column("label", sa.String(length=64), nullable=True),
        sa.Column("is_scenario", sa.Boolean(), nullable=True),
        sa.Column("unit", sa.String(length=64), nullable=True),
    )

    op.create_table(
        "calc_change",
        sa.Column(
            "calc_id",
            sa.String(length=36),
            sa.ForeignKey("calc.calc_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("ordinal", sa.Integer(), primary_key=True),
        sa.Column("area_ha", sa.Float(), nullable=True),
        sa.Column("date_min", sa.String(length=10), nullable=True),
        sa.Column("date_max", sa.String(length=10), nullable=True),
        sa.Column("delta_c_tc", sa.Float(), nullable=True),
        sa.Column("share_of_total", sa.Float(), nullable=True),
        sa.Column("cause_status", sa.String(length=16), nullable=True),
        sa.Column("evidence_json", sa.Text(), nullable=True),
        sa.Column("geometry_json", sa.Text(), nullable=True),
    )
    op.create_index("ix_calc_change_cause_status", "calc_change", ["cause_status"])

    op.create_table(
        "calc_source",
        sa.Column(
            "calc_id",
            sa.String(length=36),
            sa.ForeignKey("calc.calc_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("ordinal", sa.Integer(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=True),
        sa.Column("version", sa.String(length=64), nullable=True),
        sa.Column("sha256", sa.String(length=64), nullable=True),
        sa.Column("date", sa.String(length=10), nullable=True),
        sa.Column("uri", sa.Text(), nullable=True),
    )

    op.create_table(
        "calc_input_aoi",
        sa.Column(
            "calc_id",
            sa.String(length=36),
            sa.ForeignKey("calc.calc_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("ordinal", sa.Integer(), primary_key=True),
        sa.Column("aoi_id", sa.String(length=64), nullable=False),
    )
    op.create_index("ix_calc_input_aoi_aoi_id", "calc_input_aoi", ["aoi_id"])

    op.create_table(
        "calc_warning",
        sa.Column(
            "calc_id",
            sa.String(length=36),
            sa.ForeignKey("calc.calc_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("ordinal", sa.Integer(), primary_key=True),
        sa.Column("text", sa.Text(), nullable=True),
    )


def _create_reference_import() -> None:
    """Создаёт журнал импорта справочников."""
    op.create_table(
        "reference_import",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("relative_path", sa.Text(), nullable=False),
        sa.Column("kind", sa.String(length=64), nullable=True),
        sa.Column("sha256", sa.String(length=64), nullable=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("row_count", sa.Integer(), nullable=True),
        sa.Column(
            "imported_at",
            sa.DateTime(),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index(
        "ix_reference_import_relative_path",
        "reference_import",
        ["relative_path"],
        unique=True,
    )


# ---------------------------- справочники ----------------------------


def _upgrade_aoi() -> None:
    """Расширяет справочник участков проектными атрибутами."""
    with op.batch_alter_table("aoi") as batch:
        batch.add_column(sa.Column("region", sa.String(length=255), nullable=True))
        batch.add_column(sa.Column("analysis_start_year", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("analysis_end_year", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("selection_role", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("project_status", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("stand_age", sa.Float(), nullable=True))
        batch.add_column(
            sa.Column("dominant_species", sa.String(length=255), nullable=True)
        )
        batch.add_column(sa.Column("site_class", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("bbox_west", sa.Float(), nullable=True))
        batch.add_column(sa.Column("bbox_south", sa.Float(), nullable=True))
        batch.add_column(sa.Column("bbox_east", sa.Float(), nullable=True))
        batch.add_column(sa.Column("bbox_north", sa.Float(), nullable=True))
        batch.add_column(sa.Column("baseline_id", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("geometry_geojson", sa.Text(), nullable=True))


def _upgrade_sources() -> None:
    """Расширяет источники лицензией/DOI, заменяет ``urls`` на ``primary_url``."""
    bind = op.get_bind()
    # Сохраняем первый URL из JSON-массива, пока колонка ещё существует.
    primary_urls: dict[str, str | None] = {}
    rows = bind.execute(sa.text('SELECT source_id, urls FROM sources')).mappings()
    for row in rows:
        urls = _json_loads(row["urls"], default=None)
        if isinstance(urls, list) and urls:
            primary_urls[row["source_id"]] = urls[0]

    with op.batch_alter_table("sources") as batch:
        batch.add_column(sa.Column("primary_url", sa.Text(), nullable=True))
        batch.add_column(sa.Column("doi", sa.String(length=255), nullable=True))
        batch.add_column(sa.Column("license_url", sa.Text(), nullable=True))
        batch.add_column(sa.Column("redistribution_basis", sa.Text(), nullable=True))
        batch.add_column(sa.Column("required_attribution", sa.Text(), nullable=True))
        batch.add_column(sa.Column("access_date", sa.String(length=10), nullable=True))
        batch.drop_column("urls")

    for source_id, url in primary_urls.items():
        bind.execute(
            sa.text("UPDATE sources SET primary_url=:url WHERE source_id=:sid"),
            {"url": url, "sid": source_id},
        )


def _upgrade_baseline() -> None:
    """Заменяет ``hist_means_json`` референсными годами/средними."""
    bind = op.get_bind()
    # Разворачиваем исторические средние в явные колонки.
    hist: dict[int, tuple[int | None, float | None, int | None, float | None]] = {}
    rows = bind.execute(
        sa.text("SELECT id, hist_means_json FROM baseline")
    ).mappings()
    for row in rows:
        means = _json_loads(row["hist_means_json"], default={}) or {}
        parsed: dict[int, float] = {}
        for year, value in means.items():
            try:
                parsed[int(year)] = float(value)
            except (TypeError, ValueError):
                continue
        if parsed:
            years = sorted(parsed)
            hist[row["id"]] = (
                years[0],
                parsed[years[0]],
                years[-1],
                parsed[years[-1]],
            )

    with op.batch_alter_table("baseline") as batch:
        batch.add_column(sa.Column("reference_mean_start_year", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("reference_mean_start_tc_ha", sa.Float(), nullable=True))
        batch.add_column(sa.Column("reference_mean_end_year", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("reference_mean_end_tc_ha", sa.Float(), nullable=True))
        batch.add_column(sa.Column("baseline_delta_tc_ha", sa.Float(), nullable=True))
        batch.add_column(sa.Column("history_product", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("clipped_at_zero", sa.Boolean(), nullable=True))
        batch.drop_column("hist_means_json")

    for row_id, (ys, vs, ye, ve) in hist.items():
        delta = (ve - vs) if (vs is not None and ve is not None) else None
        bind.execute(
            sa.text(
                "UPDATE baseline SET reference_mean_start_year=:ys, "
                "reference_mean_start_tc_ha=:vs, reference_mean_end_year=:ye, "
                "reference_mean_end_tc_ha=:ve, baseline_delta_tc_ha=:delta, "
                "clipped_at_zero=:clip WHERE id=:rid"
            ),
            {
                "ys": ys,
                "vs": vs,
                "ye": ye,
                "ve": ve,
                "delta": delta,
                # Запас не обрезается нулём, если такой флаг не пришёл из данных.
                "clip": False,
                "rid": row_id,
            },
        )


def _upgrade_catalog() -> None:
    """Переименовывает ``period`` и добавляет техническое описание файлов."""
    with op.batch_alter_table("catalog") as batch:
        batch.alter_column(
            "period",
            new_column_name="observation_or_scenario_period",
            existing_type=sa.String(length=64),
            existing_nullable=True,
        )
        batch.add_column(sa.Column("data_kind", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("bands_or_fields", sa.Text(), nullable=True))
        batch.add_column(sa.Column("units", sa.String(length=128), nullable=True))
        batch.add_column(sa.Column("scale_and_offset", sa.Text(), nullable=True))
        batch.add_column(sa.Column("dtype", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("shape_rows_cols_bands", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("crs", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("pixel_size_native_units", sa.Float(), nullable=True))
        batch.add_column(sa.Column("nodata", sa.Float(), nullable=True))
        batch.add_column(sa.Column("processing", sa.Text(), nullable=True))
        batch.add_column(sa.Column("original_urls_or_inputs", sa.Text(), nullable=True))
        batch.add_column(sa.Column("license_source_ids", sa.Text(), nullable=True))
        batch.add_column(sa.Column("retrieved_or_created_date", sa.String(length=32), nullable=True))


# ------------------------------- calc -------------------------------


def _upgrade_calc_table() -> None:
    """Переименовывает ``calc_results`` в ``calc`` и добавляет поля отчёта."""
    # Старые индексы пересоздаются с новыми именами после переименования.
    op.drop_index("ix_calc_results_status", table_name="calc_results")
    op.drop_index("ix_calc_results_input_hash", table_name="calc_results")
    op.rename_table("calc_results", "calc")

    op.add_column("calc", sa.Column("schema_version", sa.String(length=8), nullable=True))
    op.add_column("calc", sa.Column("area_ha", sa.Float(), nullable=True))
    op.add_column("calc", sa.Column("year_start", sa.Integer(), nullable=True))
    op.add_column("calc", sa.Column("year_end", sa.Integer(), nullable=True))
    op.add_column("calc", sa.Column("input_geometry_json", sa.Text(), nullable=True))
    op.add_column("calc", sa.Column("computed_at", sa.String(length=40), nullable=True))
    op.add_column("calc", sa.Column("history_start_year", sa.Integer(), nullable=True))
    op.add_column("calc", sa.Column("history_end_year", sa.Integer(), nullable=True))
    op.add_column("calc", sa.Column("scenario_end_year", sa.Integer(), nullable=True))
    op.add_column(
        "calc",
        sa.Column(
            "cumulative_delta_tc_ha",
            sa.Float(),
            nullable=False,
            server_default="0",
        ),
    )
    op.add_column(
        "calc",
        sa.Column(
            "cumulative_emissions_t_co2e",
            sa.Float(),
            nullable=False,
            server_default="0",
        ),
    )
    op.add_column("calc", sa.Column("params_json", sa.Text(), nullable=True))
    op.add_column("calc", sa.Column("methodology_json", sa.Text(), nullable=True))
    op.add_column("calc", sa.Column("normalized_at", sa.DateTime(), nullable=True))


def _as_int(value: Any) -> int | None:
    """Целое число как ``int`` (``None`` или мусор остаются ``None``)."""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_float(value: Any) -> float | None:
    """Число как ``float`` (``None`` или мусор остаются ``None``)."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _dict_or_empty(value: Any) -> dict:
    """Словарь или пустой словарь (валидный JSON не обязан быть объектом)."""
    return value if isinstance(value, dict) else {}


def _report_calc_values(report: dict) -> dict[str, Any]:
    """Денормализованные поля ``calc`` из отчёта (с безопасными дефолтами)."""
    input_info = _dict_or_empty(report.get("input"))
    dates = _dict_or_empty(report.get("dates"))
    yearly = _dict_or_empty(report.get("yearly"))

    area_ha = _as_float(input_info.get("area_ha"))
    year_start = _as_int(input_info.get("year_start"))
    year_end = _as_int(input_info.get("year_end"))

    cum_delta = _as_float(yearly.get("cumulative_delta_tc_ha"))
    cum_emissions = _as_float(yearly.get("cumulative_emissions_t_co2e"))

    return {
        "schema_version": report.get("schema_version") or "1.0",
        "area_ha": area_ha if area_ha is not None else 0.0,
        "year_start": year_start if year_start is not None else 0,
        "year_end": year_end if year_end is not None else 0,
        "input_geometry_json": _json_dumps(input_info.get("geometry")),
        "computed_at": _serialize_datetime(dates.get("computed_at")),
        # Приватные годы приводим к int, как в app.db.normalize.
        "history_start_year": _as_int(dates.get("history_start_year")),
        "history_end_year": _as_int(dates.get("history_end_year")),
        "scenario_end_year": _as_int(dates.get("scenario_end_year")),
        "cumulative_delta_tc_ha": (
            cum_delta if cum_delta is not None else 0.0
        ),
        "cumulative_emissions_t_co2e": (
            cum_emissions if cum_emissions is not None else 0.0
        ),
        "params_json": _json_dumps(report.get("params")),
        "methodology_json": _json_dumps(report.get("methodology")),
    }


def _serialize_datetime(value: Any) -> str | None:
    """Строковое представление метки времени отчёта для ``computed_at``."""
    if value is None:
        return None
    if isinstance(value, str):
        return value[:40]
    return str(value)[:40]


def _backfill_calc_columns() -> None:
    """Заполняет новые колонки ``calc`` из ``report_json``."""
    bind = op.get_bind()
    # Материализуем строки до UPDATE: нельзя итерировать открытый курсор
    # по таблице, которую в этом же цикле модифицируем.
    rows = list(
        bind.execute(sa.text("SELECT calc_id, report_json FROM calc")).mappings()
    )
    for row in rows:
        # Валидный JSON, но не объект (``"[1]"``), не должен ронять перенос.
        report = _dict_or_empty(_json_loads(row["report_json"], default={}))
        values = _report_calc_values(report)
        values["calc_id"] = row["calc_id"]
        values["normalized_at"] = _naive_utc_now()
        bind.execute(
            sa.text(
                "UPDATE calc SET schema_version=:schema_version, area_ha=:area_ha, "
                "year_start=:year_start, year_end=:year_end, "
                "input_geometry_json=:input_geometry_json, computed_at=:computed_at, "
                "history_start_year=:history_start_year, "
                "history_end_year=:history_end_year, "
                "scenario_end_year=:scenario_end_year, "
                "cumulative_delta_tc_ha=:cumulative_delta_tc_ha, "
                "cumulative_emissions_t_co2e=:cumulative_emissions_t_co2e, "
                "params_json=:params_json, methodology_json=:methodology_json, "
                "normalized_at=:normalized_at WHERE calc_id=:calc_id"
            ),
            values,
        )


def _tighten_calc_columns() -> None:
    """Делает обязательные поля ``calc`` NOT NULL после переноса данных."""
    with op.batch_alter_table("calc") as batch:
        batch.alter_column(
            "schema_version", existing_type=sa.String(length=8), nullable=False
        )
        batch.alter_column("area_ha", existing_type=sa.Float(), nullable=False)
        batch.alter_column("year_start", existing_type=sa.Integer(), nullable=False)
        batch.alter_column("year_end", existing_type=sa.Integer(), nullable=False)


def _create_calc_indexes() -> None:
    """Индексы ``calc`` под имена моделей."""
    op.create_index("ix_calc_status", "calc", ["status"])
    op.create_index("ix_calc_input_hash", "calc", ["input_hash"], unique=True)
    op.create_index("ix_calc_year_start", "calc", ["year_start"])
    op.create_index("ix_calc_year_end", "calc", ["year_end"])
    op.create_index("ix_calc_created_at", "calc", ["created_at"])


# ---------------------------- data-migration ----------------------------


def _delete_children(bind, calc_id: str) -> None:
    """Идемпотентность: чистит дочерние строки расчёта перед вставкой."""
    for table in (
        "calc_stock",
        "calc_stock_by_aoi",
        "calc_yearly",
        "calc_units",
        "calc_uncertainty",
        "calc_change",
        "calc_source",
        "calc_input_aoi",
        "calc_warning",
    ):
        bind.execute(
            sa.text(f"DELETE FROM {table} WHERE calc_id=:cid"), {"cid": calc_id}
        )


def _insert_stock(bind, calc_id: str, report: dict) -> None:
    stock = report.get("stock")
    if not isinstance(stock, dict):
        return
    bind.execute(
        sa.text(
            "INSERT INTO calc_stock (calc_id, current_tc_ha, year, pool, total_tc, "
            "suitable_area_ha, suitable_data_share) VALUES "
            "(:calc_id, :current_tc_ha, :year, :pool, :total_tc, "
            ":suitable_area_ha, :suitable_data_share)"
        ),
        {
            "calc_id": calc_id,
            "current_tc_ha": _as_float(stock.get("current_tc_ha")),
            "year": _as_int(stock.get("year")),
            "pool": stock.get("pool"),
            "total_tc": _as_float(stock.get("total_tc")),
            "suitable_area_ha": _as_float(stock.get("suitable_area_ha")),
            "suitable_data_share": _as_float(stock.get("suitable_data_share")),
        },
    )

    # ``aoi_id`` — часть PK: строки без участка и повторные участки
    # пропускаем (первое вхождение сохраняется), как в app.db.normalize.
    seen: set[str] = set()
    for ordinal, item in enumerate(stock.get("by_aoi") or []):
        if not isinstance(item, dict) or item.get("aoi_id") is None:
            continue
        aoi_id = str(item["aoi_id"])
        if aoi_id in seen:
            continue
        seen.add(aoi_id)
        bind.execute(
            sa.text(
                "INSERT INTO calc_stock_by_aoi (calc_id, aoi_id, ordinal, "
                "current_tc_ha, area_ha, total_tc) VALUES "
                "(:calc_id, :aoi_id, :ordinal, :current_tc_ha, :area_ha, :total_tc)"
            ),
            {
                "calc_id": calc_id,
                "aoi_id": aoi_id,
                "ordinal": ordinal,
                "current_tc_ha": _as_float(item.get("current_tc_ha")),
                "area_ha": _as_float(item.get("area_ha")),
                "total_tc": _as_float(item.get("total_tc")),
            },
        )


def _insert_yearly(bind, calc_id: str, report: dict) -> None:
    yearly = report.get("yearly")
    if not isinstance(yearly, dict):
        return
    # ``year`` — часть PK: повторные годы пропускаем (первое вхождение
    # сохраняется), чтобы перенос не падал на IntegrityError.
    seen: set[int] = set()
    for point in yearly.get("points") or []:
        if not isinstance(point, dict):
            continue
        year = _as_int(point.get("year"))
        if year is None or year in seen:
            continue
        seen.add(year)
        bind.execute(
            sa.text(
                "INSERT INTO calc_yearly (calc_id, year, stock_tc_ha, delta_tc_ha, "
                "emissions_t_co2e) VALUES "
                "(:calc_id, :year, :stock_tc_ha, :delta_tc_ha, :emissions_t_co2e)"
            ),
            {
                "calc_id": calc_id,
                "year": year,
                "stock_tc_ha": _as_float(point.get("stock_tc_ha")),
                "delta_tc_ha": _as_float(point.get("delta_tc_ha")),
                "emissions_t_co2e": _as_float(point.get("emissions_t_co2e")),
            },
        )


def _insert_units(bind, calc_id: str, report: dict) -> None:
    units = report.get("units")
    if not isinstance(units, dict) or not units:
        return
    bind.execute(
        sa.text(
            "INSERT INTO calc_units (calc_id, agb, stock, emissions, area, unit, "
            "potential_units, buffer_t_co2e, r_adj_t_co2e, e_t_co2e_ha_yr, "
            "delta_c_tc_total, delta_c_tc_ha, r_t_co2e, h_t_co2e, h_over_r, "
            "unc_share, v_low_rub, v_base_rub, v_high_rub) VALUES "
            "(:calc_id, :agb, :stock, :emissions, :area, :unit, :potential_units, "
            ":buffer_t_co2e, :r_adj_t_co2e, :e_t_co2e_ha_yr, :delta_c_tc_total, "
            ":delta_c_tc_ha, :r_t_co2e, :h_t_co2e, :h_over_r, :unc_share, "
            ":v_low_rub, :v_base_rub, :v_high_rub)"
        ),
        {
            "calc_id": calc_id,
            "agb": units.get("agb"),
            "stock": units.get("stock"),
            "emissions": units.get("emissions"),
            "area": units.get("area"),
            "unit": units.get("unit"),
            "potential_units": _as_int(units.get("potential_units")),
            "buffer_t_co2e": _as_float(units.get("buffer_t_co2e")),
            "r_adj_t_co2e": _as_float(units.get("r_adj_t_co2e")),
            "e_t_co2e_ha_yr": _as_float(units.get("e_t_co2e_ha_yr")),
            "delta_c_tc_total": _as_float(units.get("delta_c_tc_total")),
            "delta_c_tc_ha": _as_float(units.get("delta_c_tc_ha")),
            "r_t_co2e": _as_float(units.get("r_t_co2e")),
            "h_t_co2e": _as_float(units.get("h_t_co2e")),
            "h_over_r": _as_float(units.get("h_over_r")),
            "unc_share": _as_float(units.get("unc_share")),
            "v_low_rub": _as_float(units.get("v_low_rub")),
            "v_base_rub": _as_float(units.get("v_base_rub")),
            "v_high_rub": _as_float(units.get("v_high_rub")),
        },
    )


def _insert_uncertainty(bind, calc_id: str, report: dict) -> None:
    unc = report.get("uncertainty")
    if not isinstance(unc, dict) or not unc:
        return
    bind.execute(
        sa.text(
            "INSERT INTO calc_uncertainty (calc_id, \"lower\", \"upper\", label, "
            "is_scenario, unit) VALUES "
            "(:calc_id, :lower, :upper, :label, :is_scenario, :unit)"
        ),
        {
            "calc_id": calc_id,
            "lower": _as_float(unc.get("lower")),
            "upper": _as_float(unc.get("upper")),
            "label": unc.get("label"),
            "is_scenario": unc.get("is_scenario"),
            "unit": unc.get("unit"),
        },
    )


def _insert_changes(bind, calc_id: str, report: dict) -> None:
    changes = report.get("changes_geojson")
    if not isinstance(changes, dict):
        return
    features = changes.get("features")
    if not isinstance(features, list):
        return
    for ordinal, feature in enumerate(features):
        # Фича/свойства обязаны быть объектами: иначе перенос падал бы на
        # валидном JSON, но мусорной структуре отчёта.
        if not isinstance(feature, dict):
            continue
        props = _dict_or_empty(feature.get("properties"))
        bind.execute(
            sa.text(
                "INSERT INTO calc_change (calc_id, ordinal, area_ha, date_min, "
                "date_max, delta_c_tc, share_of_total, cause_status, evidence_json, "
                "geometry_json) VALUES "
                "(:calc_id, :ordinal, :area_ha, :date_min, :date_max, :delta_c_tc, "
                ":share_of_total, :cause_status, :evidence_json, :geometry_json)"
            ),
            {
                "calc_id": calc_id,
                "ordinal": ordinal,
                "area_ha": _as_float(props.get("area_ha")),
                "date_min": _serialize_date(props.get("date_min")),
                "date_max": _serialize_date(props.get("date_max")),
                "delta_c_tc": _as_float(props.get("delta_c_tc")),
                "share_of_total": _as_float(props.get("share_of_total")),
                "cause_status": props.get("cause_status"),
                "evidence_json": _json_dumps(props.get("evidence")),
                "geometry_json": _json_dumps(feature.get("geometry")),
            },
        )


def _insert_sources(bind, calc_id: str, report: dict) -> None:
    sources = report.get("sources")
    if not isinstance(sources, list):
        return
    for ordinal, src in enumerate(sources):
        if not isinstance(src, dict):
            continue
        bind.execute(
            sa.text(
                "INSERT INTO calc_source (calc_id, ordinal, name, version, sha256, "
                "date, uri) VALUES "
                "(:calc_id, :ordinal, :name, :version, :sha256, :date, :uri)"
            ),
            {
                "calc_id": calc_id,
                "ordinal": ordinal,
                "name": src.get("name"),
                "version": src.get("version"),
                "sha256": src.get("sha256"),
                "date": _serialize_date(src.get("date")),
                "uri": src.get("uri"),
            },
        )


def _insert_input_aoi(bind, calc_id: str, report: dict) -> None:
    input_info = report.get("input")
    if not isinstance(input_info, dict):
        return
    aoi_ids = input_info.get("aoi_ids")
    if not isinstance(aoi_ids, list):
        return
    for ordinal, aoi_id in enumerate(aoi_ids):
        # ``aoi_id`` NOT NULL: строку без участка не вставить, пропускаем.
        if aoi_id is None:
            continue
        bind.execute(
            sa.text(
                "INSERT INTO calc_input_aoi (calc_id, ordinal, aoi_id) "
                "VALUES (:calc_id, :ordinal, :aoi_id)"
            ),
            {"calc_id": calc_id, "ordinal": ordinal, "aoi_id": str(aoi_id)},
        )


def _insert_warnings(bind, calc_id: str, report: dict) -> None:
    warnings = report.get("warnings")
    if not isinstance(warnings, list):
        return
    for ordinal, text in enumerate(warnings):
        if text is None:
            continue
        bind.execute(
            sa.text(
                'INSERT INTO calc_warning (calc_id, ordinal, "text") '
                "VALUES (:calc_id, :ordinal, :text)"
            ),
            {"calc_id": calc_id, "ordinal": ordinal, "text": str(text)},
        )


def _serialize_date(value: Any) -> str | None:
    """Дата события/источника в ``YYYY-MM-DD`` (строки обрезаются до 10)."""
    if value is None:
        return None
    return str(value)[:10]


def _migrate_report_data() -> None:
    """Переносит ``report_json`` каждой строки в дочерние таблицы."""
    bind = op.get_bind()
    # Материализуем строки до цикла: внутри цикла пишем в дочерние таблицы,
    # открытый курсор по ``calc`` не должен зависеть от этих операций.
    rows = list(
        bind.execute(sa.text("SELECT calc_id, report_json FROM calc")).mappings()
    )
    for row in rows:
        calc_id = row["calc_id"]
        report = _dict_or_empty(_json_loads(row["report_json"], default={}))
        _delete_children(bind, calc_id)
        _insert_stock(bind, calc_id, report)
        _insert_yearly(bind, calc_id, report)
        _insert_units(bind, calc_id, report)
        _insert_uncertainty(bind, calc_id, report)
        _insert_changes(bind, calc_id, report)
        _insert_sources(bind, calc_id, report)
        _insert_input_aoi(bind, calc_id, report)
        _insert_warnings(bind, calc_id, report)


# ------------------------------ upgrade / downgrade ------------------------------


def upgrade() -> None:
    _upgrade_aoi()
    _upgrade_sources()
    _upgrade_baseline()
    _upgrade_catalog()

    _upgrade_calc_table()
    _backfill_calc_columns()
    _tighten_calc_columns()
    _create_calc_indexes()

    _create_calc_children()
    _create_reference_import()

    _migrate_report_data()


def _downgrade_catalog() -> None:
    with op.batch_alter_table("catalog") as batch:
        batch.drop_column("retrieved_or_created_date")
        batch.drop_column("license_source_ids")
        batch.drop_column("original_urls_or_inputs")
        batch.drop_column("processing")
        batch.drop_column("nodata")
        batch.drop_column("pixel_size_native_units")
        batch.drop_column("crs")
        batch.drop_column("shape_rows_cols_bands")
        batch.drop_column("dtype")
        batch.drop_column("scale_and_offset")
        batch.drop_column("units")
        batch.drop_column("bands_or_fields")
        batch.drop_column("data_kind")
        batch.alter_column(
            "observation_or_scenario_period",
            new_column_name="period",
            existing_type=sa.String(length=64),
            existing_nullable=True,
        )


def _downgrade_baseline() -> None:
    bind = op.get_bind()
    hist: dict[int, str | None] = {}
    rows = bind.execute(
        sa.text(
            "SELECT id, reference_mean_start_year, reference_mean_start_tc_ha, "
            "reference_mean_end_year, reference_mean_end_tc_ha FROM baseline"
        )
    ).mappings()
    for row in rows:
        means: dict[str, float] = {}
        if (
            row["reference_mean_start_year"] is not None
            and row["reference_mean_start_tc_ha"] is not None
        ):
            means[str(row["reference_mean_start_year"])] = row[
                "reference_mean_start_tc_ha"
            ]
        if (
            row["reference_mean_end_year"] is not None
            and row["reference_mean_end_tc_ha"] is not None
        ):
            means[str(row["reference_mean_end_year"])] = row[
                "reference_mean_end_tc_ha"
            ]
        hist[row["id"]] = _json_dumps(means) if means else None

    with op.batch_alter_table("baseline") as batch:
        batch.add_column(sa.Column("hist_means_json", sa.Text(), nullable=True))
        batch.drop_column("clipped_at_zero")
        batch.drop_column("history_product")
        batch.drop_column("baseline_delta_tc_ha")
        batch.drop_column("reference_mean_end_tc_ha")
        batch.drop_column("reference_mean_end_year")
        batch.drop_column("reference_mean_start_tc_ha")
        batch.drop_column("reference_mean_start_year")

    for row_id, value in hist.items():
        bind.execute(
            sa.text("UPDATE baseline SET hist_means_json=:value WHERE id=:rid"),
            {"value": value, "rid": row_id},
        )


def _downgrade_sources() -> None:
    bind = op.get_bind()
    urls: dict[str, str | None] = {}
    rows = bind.execute(
        sa.text("SELECT source_id, primary_url FROM sources")
    ).mappings()
    for row in rows:
        urls[row["source_id"]] = (
            _json_dumps([row["primary_url"]]) if row["primary_url"] else None
        )

    with op.batch_alter_table("sources") as batch:
        batch.add_column(sa.Column("urls", sa.Text(), nullable=True))
        batch.drop_column("access_date")
        batch.drop_column("required_attribution")
        batch.drop_column("redistribution_basis")
        batch.drop_column("license_url")
        batch.drop_column("doi")
        batch.drop_column("primary_url")

    for source_id, value in urls.items():
        bind.execute(
            sa.text("UPDATE sources SET urls=:value WHERE source_id=:sid"),
            {"value": value, "sid": source_id},
        )


def _downgrade_aoi() -> None:
    with op.batch_alter_table("aoi") as batch:
        batch.drop_column("geometry_geojson")
        batch.drop_column("baseline_id")
        batch.drop_column("bbox_north")
        batch.drop_column("bbox_east")
        batch.drop_column("bbox_south")
        batch.drop_column("bbox_west")
        batch.drop_column("site_class")
        batch.drop_column("dominant_species")
        batch.drop_column("stand_age")
        batch.drop_column("project_status")
        batch.drop_column("selection_role")
        batch.drop_column("analysis_end_year")
        batch.drop_column("analysis_start_year")
        batch.drop_column("region")


def _downgrade_calc() -> None:
    """Возвращает ``calc`` к схеме 0001 (``report_json`` сохраняется)."""
    op.drop_index("ix_calc_created_at", table_name="calc")
    op.drop_index("ix_calc_year_end", table_name="calc")
    op.drop_index("ix_calc_year_start", table_name="calc")
    op.drop_index("ix_calc_input_hash", table_name="calc")
    op.drop_index("ix_calc_status", table_name="calc")

    with op.batch_alter_table("calc") as batch:
        batch.drop_column("normalized_at")
        batch.drop_column("methodology_json")
        batch.drop_column("params_json")
        batch.drop_column("cumulative_emissions_t_co2e")
        batch.drop_column("cumulative_delta_tc_ha")
        batch.drop_column("scenario_end_year")
        batch.drop_column("history_end_year")
        batch.drop_column("history_start_year")
        batch.drop_column("computed_at")
        batch.drop_column("input_geometry_json")
        batch.drop_column("year_end")
        batch.drop_column("year_start")
        batch.drop_column("area_ha")
        batch.drop_column("schema_version")

    op.rename_table("calc", "calc_results")
    op.create_index("ix_calc_results_status", "calc_results", ["status"])
    op.create_index(
        "ix_calc_results_input_hash", "calc_results", ["input_hash"], unique=True
    )


def downgrade() -> None:
    op.drop_table("calc_warning")
    op.drop_index("ix_calc_input_aoi_aoi_id", table_name="calc_input_aoi")
    op.drop_table("calc_input_aoi")
    op.drop_table("calc_source")
    op.drop_index("ix_calc_change_cause_status", table_name="calc_change")
    op.drop_table("calc_change")
    op.drop_table("calc_uncertainty")
    op.drop_table("calc_units")
    op.drop_index("ix_calc_yearly_year", table_name="calc_yearly")
    op.drop_table("calc_yearly")
    op.drop_index("ix_calc_stock_by_aoi_aoi_id", table_name="calc_stock_by_aoi")
    op.drop_table("calc_stock_by_aoi")
    op.drop_table("calc_stock")

    op.drop_index("ix_reference_import_relative_path", table_name="reference_import")
    op.drop_table("reference_import")

    _downgrade_calc()
    _downgrade_catalog()
    _downgrade_baseline()
    _downgrade_sources()
    _downgrade_aoi()

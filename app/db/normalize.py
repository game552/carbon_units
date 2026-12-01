"""Нормализация отчёта расчёта в таблицы ``calc_*`` и обратная сборка.

Модуль — единственное место, где структура отчёта контракта 1.2 переводится
в реляционные строки и обратно. Репозиторий (:mod:`app.db.repository`)
использует его для записи и чтения, ``report_json`` в шапке ``calc``
остаётся снапшотом/страховкой на случай неполной нормализации.

Правила:
- ``report_to_rows`` раскладывает отчёт на строки, не трогая БД;
- ``write_report_rows`` в одной транзакции пишет шапку и дочерние строки
  (дочерние предварительно удаляются — операция идемпотентна);
- ``read_report_dict`` собирает отчёт обратно из таблиц, сохраняя порядок
  массивов через ``ordinal``; при неполноте возвращает ``None``;
- JSON-поля (геометрия, evidence, параметры) хранятся как ``TEXT``.

Набор необязательных блоков (``stock``/``units``/``warnings``...) при чтении
определяется по снапшоту ``report_json``: значения всегда берутся из таблиц,
снапшот нужен только чтобы не добавлять в ответ поля, которых в отчёте не было.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any

from sqlalchemy import delete, insert, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.db import models

# Дочерние таблицы отчёта в порядке полной замены.
_CHILD_MODELS = (
    models.CalcStock,
    models.CalcStockByAoi,
    models.CalcYearly,
    models.CalcUnits,
    models.CalcUncertainty,
    models.CalcChange,
    models.CalcSource,
    models.CalcInputAoi,
    models.CalcWarning,
)

# Колонки блока ``units`` отчёта (единицы и технические величины).
_UNITS_FIELDS = (
    "agb",
    "stock",
    "emissions",
    "area",
    "unit",
    "potential_units",
    "buffer_t_co2e",
    "r_adj_t_co2e",
    "e_t_co2e_ha_yr",
    "delta_c_tc_total",
    "delta_c_tc_ha",
    "r_t_co2e",
    "h_t_co2e",
    "h_over_r",
    "unc_share",
    "v_low_rub",
    "v_base_rub",
    "v_high_rub",
)


# ------------------------------- JSON-хелперы -------------------------------


def _json_dumps(value: Any) -> str | None:
    """Канонический JSON в TEXT (``None`` остаётся ``None``)."""
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _json_loads(value: str | None, default: Any = None) -> Any:
    """JSON из TEXT; пустое или битое значение даёт ``default``."""
    if value is None or value == "":
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


# Публичные алиасы для соседнего репозитория: один канонический JSON-хелпер.
json_dumps = _json_dumps
json_loads = _json_loads


def _serialize_datetime(value: Any) -> str | None:
    """Метка времени отчёта строкой (колонка ``computed_at``, до 40 символов)."""
    if value is None:
        return None
    if isinstance(value, str):
        return value[:40]
    if isinstance(value, datetime):
        return value.isoformat()[:40]
    return str(value)[:40]


def _serialize_date(value: Any) -> str | None:
    """Дата события/источника в ``YYYY-MM-DD`` (строки обрезаются до 10)."""
    if value is None:
        return None
    if isinstance(value, (date, datetime)):
        return value.isoformat()[:10]
    return str(value)[:10]


def _as_float(value: Any) -> float | None:
    """Число как ``float`` (``None`` остаётся ``None``)."""
    if value is None:
        return None
    return float(value)


def _as_int(value: Any) -> int | None:
    """Целое число как ``int`` (``None`` остаётся ``None``)."""
    if value is None:
        return None
    return int(value)


def _dict_or_empty(value: Any) -> dict:
    """Словарь или пустой словарь (толерантность к ``None``/мусору)."""
    return value if isinstance(value, dict) else {}


def _list_or_empty(value: Any) -> list:
    """Список или пустой список (толерантность к ``None``/мусору)."""
    return list(value) if isinstance(value, (list, tuple)) else []


# ------------------------------ отчёт -> строки ------------------------------


def _header_row(report: dict) -> dict:
    """Денормализованные поля шапки ``calc`` из отчёта."""
    input_info = _dict_or_empty(report.get("input"))
    dates = _dict_or_empty(report.get("dates"))
    yearly = _dict_or_empty(report.get("yearly"))

    area_ha = _as_float(input_info.get("area_ha"))
    year_start = _as_int(input_info.get("year_start"))
    year_end = _as_int(input_info.get("year_end"))
    cumulative_delta = _as_float(yearly.get("cumulative_delta_tc_ha"))
    cumulative_emissions = _as_float(yearly.get("cumulative_emissions_t_co2e"))

    return {
        "status": report.get("status") or "failed",
        "status_reason": report.get("status_reason"),
        "schema_version": report.get("schema_version") or "1.0",
        "area_ha": area_ha if area_ha is not None else 0.0,
        "year_start": year_start if year_start is not None else 0,
        "year_end": year_end if year_end is not None else 0,
        "input_geometry_json": _json_dumps(input_info.get("geometry")),
        "computed_at": _serialize_datetime(dates.get("computed_at")),
        "history_start_year": _as_int(dates.get("history_start_year")),
        "history_end_year": _as_int(dates.get("history_end_year")),
        "scenario_end_year": _as_int(dates.get("scenario_end_year")),
        "cumulative_delta_tc_ha": (
            cumulative_delta if cumulative_delta is not None else 0.0
        ),
        "cumulative_emissions_t_co2e": (
            cumulative_emissions if cumulative_emissions is not None else 0.0
        ),
        "params_json": _json_dumps(report.get("params")),
        "methodology_json": _json_dumps(report.get("methodology")),
        # Снапшот отчёта: страховка при неполной нормализации.
        "report_json": _json_dumps(report) or "{}",
    }


def _stock_rows(report: dict) -> tuple[dict | None, list[dict]]:
    """Сводный запас и строки запаса по участкам."""
    stock = report.get("stock")
    if not isinstance(stock, dict):
        return None, []

    stock_row = {
        "current_tc_ha": _as_float(stock.get("current_tc_ha")),
        "year": _as_int(stock.get("year")),
        "pool": stock.get("pool"),
        "total_tc": _as_float(stock.get("total_tc")),
        "suitable_area_ha": _as_float(stock.get("suitable_area_ha")),
        "suitable_data_share": _as_float(stock.get("suitable_data_share")),
    }

    by_aoi: list[dict] = []
    for ordinal, item in enumerate(_list_or_empty(stock.get("by_aoi"))):
        if not isinstance(item, dict) or item.get("aoi_id") is None:
            # Участок — часть первичного ключа; строку без него не вставить.
            continue
        by_aoi.append(
            {
                "aoi_id": str(item["aoi_id"]),
                "ordinal": ordinal,
                "current_tc_ha": _as_float(item.get("current_tc_ha")),
                "area_ha": _as_float(item.get("area_ha")),
                "total_tc": _as_float(item.get("total_tc")),
            }
        )
    return stock_row, by_aoi


def _yearly_rows(report: dict) -> list[dict]:
    """Точки годового ряда (год — ключ, поэтому без него точка пропускается)."""
    yearly = _dict_or_empty(report.get("yearly"))
    rows: list[dict] = []
    for point in _list_or_empty(yearly.get("points")):
        if not isinstance(point, dict) or point.get("year") is None:
            continue
        rows.append(
            {
                "year": _as_int(point["year"]),
                "stock_tc_ha": _as_float(point.get("stock_tc_ha")),
                "delta_tc_ha": _as_float(point.get("delta_tc_ha")),
                "emissions_t_co2e": _as_float(point.get("emissions_t_co2e")),
            }
        )
    return rows


def _units_row(report: dict) -> dict | None:
    """Блок единиц; отсутствие блока — ``None`` (не подставляем нули)."""
    units = report.get("units")
    if not isinstance(units, dict):
        return None
    total_units = units.get("potential_units")
    return {
        "agb": units.get("agb"),
        "stock": units.get("stock"),
        "emissions": units.get("emissions"),
        "area": units.get("area"),
        "unit": units.get("unit"),
        "potential_units": _as_int(total_units),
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
    }


def _uncertainty_row(report: dict) -> dict | None:
    """Блок неопределённости; отсутствие блока — ``None``."""
    uncertainty = report.get("uncertainty")
    if not isinstance(uncertainty, dict):
        return None
    is_scenario = uncertainty.get("is_scenario")
    return {
        "lower": _as_float(uncertainty.get("lower")),
        "upper": _as_float(uncertainty.get("upper")),
        "label": uncertainty.get("label"),
        "is_scenario": bool(is_scenario) if is_scenario is not None else None,
        "unit": uncertainty.get("unit"),
    }


def _change_rows(report: dict) -> list[dict]:
    """Строки изменений из ``changes_geojson.features`` (порядок сохраняется)."""
    changes = _dict_or_empty(report.get("changes_geojson"))
    rows: list[dict] = []
    for ordinal, feature in enumerate(_list_or_empty(changes.get("features"))):
        feature = _dict_or_empty(feature)
        props = _dict_or_empty(feature.get("properties"))
        rows.append(
            {
                "ordinal": ordinal,
                "area_ha": _as_float(props.get("area_ha")),
                "date_min": _serialize_date(props.get("date_min")),
                "date_max": _serialize_date(props.get("date_max")),
                "delta_c_tc": _as_float(props.get("delta_c_tc")),
                "share_of_total": _as_float(props.get("share_of_total")),
                "cause_status": props.get("cause_status"),
                "evidence_json": _json_dumps(props.get("evidence")),
                "geometry_json": _json_dumps(feature.get("geometry")),
            }
        )
    return rows


def _source_rows(report: dict) -> list[dict]:
    """Строки источников; порядок ``sources`` сохраняется через ``ordinal``."""
    rows: list[dict] = []
    for ordinal, source in enumerate(_list_or_empty(report.get("sources"))):
        source = _dict_or_empty(source)
        rows.append(
            {
                "ordinal": ordinal,
                "name": source.get("name"),
                "version": source.get("version"),
                "sha256": source.get("sha256"),
                "date": _serialize_date(source.get("date")),
                "uri": source.get("uri"),
            }
        )
    return rows


def _input_aoi_rows(report: dict) -> list[dict]:
    """Идентификаторы входных участков с сохранением порядка ``input.aoi_ids``."""
    input_info = _dict_or_empty(report.get("input"))
    rows: list[dict] = []
    for ordinal, aoi_id in enumerate(_list_or_empty(input_info.get("aoi_ids"))):
        if aoi_id is None:
            continue
        rows.append({"ordinal": ordinal, "aoi_id": str(aoi_id)})
    return rows


def _warning_rows(report: dict) -> list[dict]:
    """Предупреждения отчёта с сохранением порядка."""
    return [
        {"ordinal": ordinal, "text": str(text)}
        for ordinal, text in enumerate(_list_or_empty(report.get("warnings")))
        if text is not None
    ]


def _unique_rows(rows: list[dict], key: str) -> list[dict]:
    """Убирает строки с повторяющимся ключом (ключ — часть первичного ключа).

    Побеждает первое вхождение: последующие строки с тем же ``key``
    пропускаются. Так дубли в отчёте не приводят к ``IntegrityError`` и
    результат детерминирован; порядок уникальных строк сохраняется.
    """
    unique: list[dict] = []
    seen: set = set()
    for row in rows:
        value = row.get(key)
        if value in seen:
            continue
        seen.add(value)
        unique.append(row)
    return unique


def report_to_rows(report: dict) -> dict:
    """Раскладывает отчёт контракта 1.2 на строки таблиц слоя персистентности.

    Возвращает словарь:
    ``header`` (поля шапки ``calc``), ``stock`` (строка или ``None``),
    ``stock_by_aoi``, ``yearly``, ``units`` (строка или ``None``),
    ``uncertainty`` (строка или ``None``), ``changes``, ``sources``,
    ``input_aoi``, ``warnings`` — все списки уже содержат ``ordinal``/ключи.

    ``calc_id``/``input_hash``/``created_at``/``normalized_at`` в шапку не
    входят: их проставляет :func:`write_report_rows`.
    """
    stock_row, stock_by_aoi = _stock_rows(report)
    return {
        "header": _header_row(report),
        "stock": stock_row,
        # ``aoi_id``/``year`` — части первичных ключей детей: дубли пропускаем.
        "stock_by_aoi": _unique_rows(stock_by_aoi, "aoi_id"),
        "yearly": _unique_rows(_yearly_rows(report), "year"),
        "units": _units_row(report),
        "uncertainty": _uncertainty_row(report),
        "changes": _change_rows(report),
        "sources": _source_rows(report),
        "input_aoi": _input_aoi_rows(report),
        "warnings": _warning_rows(report),
    }


# ------------------------------ строки в БД ------------------------------


def _insert_rows(session: Session, model: type, calc_id: str, rows: list[dict]) -> None:
    """Executemany-вставка дочерних строк с общим ``calc_id``."""
    if not rows:
        return
    session.execute(
        insert(model),
        [{**row, "calc_id": calc_id} for row in rows],
    )


def write_report_rows(
    session: Session,
    report: dict,
    calc_id: str,
    input_hash: str,
    created_at: datetime | None = None,
) -> None:
    """Пишет шапку и дочерние строки отчёта в переданной сессии.

    Операция идемпотентна: шапка upsert-ится по ``calc_id`` (при обновлении
    ``created_at`` сохраняется), дочерние строки расчёта удаляются и
    вставляются заново. Коммит — на вызывающем коде; функция лишь выполняет
    запросы в текущей транзакции.

    ``created_at`` учитывается только при создании новой шапки.
    """
    rows = report_to_rows(report)
    cid = str(calc_id)

    header = dict(rows["header"])
    header["calc_id"] = cid
    header["input_hash"] = input_hash
    header["normalized_at"] = models.utcnow()
    if created_at is not None:
        header["created_at"] = created_at

    stmt = sqlite_insert(models.Calc).values(**header)
    update_cols = {
        key: getattr(stmt.excluded, key)
        for key in header
        if key not in ("calc_id", "created_at")
    }
    session.execute(
        stmt.on_conflict_do_update(index_elements=["calc_id"], set_=update_cols)
    )

    # Полная замена дочерних строк: старые значения не должны пережить апдейт.
    for model in _CHILD_MODELS:
        session.execute(delete(model).where(model.calc_id == cid))

    _insert_rows(
        session,
        models.CalcStock,
        cid,
        [rows["stock"]] if rows["stock"] is not None else [],
    )
    _insert_rows(session, models.CalcStockByAoi, cid, rows["stock_by_aoi"])
    _insert_rows(session, models.CalcYearly, cid, rows["yearly"])
    _insert_rows(
        session,
        models.CalcUnits,
        cid,
        [rows["units"]] if rows["units"] is not None else [],
    )
    _insert_rows(
        session,
        models.CalcUncertainty,
        cid,
        [rows["uncertainty"]] if rows["uncertainty"] is not None else [],
    )
    _insert_rows(session, models.CalcChange, cid, rows["changes"])
    _insert_rows(session, models.CalcSource, cid, rows["sources"])
    _insert_rows(session, models.CalcInputAoi, cid, rows["input_aoi"])
    _insert_rows(session, models.CalcWarning, cid, rows["warnings"])


# ------------------------------ строки -> отчёт ------------------------------


def _load_children(session: Session, calc_id: str) -> dict[str, Any]:
    """Один проход по дочерним таблицам: строки и списки в порядке ``ordinal``."""
    cid = str(calc_id)
    return {
        "stock": session.get(models.CalcStock, cid),
        "stock_by_aoi": list(
            session.scalars(
                select(models.CalcStockByAoi)
                .where(models.CalcStockByAoi.calc_id == cid)
                .order_by(models.CalcStockByAoi.ordinal, models.CalcStockByAoi.aoi_id)
            ).all()
        ),
        "yearly": list(
            session.scalars(
                select(models.CalcYearly)
                .where(models.CalcYearly.calc_id == cid)
                .order_by(models.CalcYearly.year)
            ).all()
        ),
        "units": session.get(models.CalcUnits, cid),
        "uncertainty": session.get(models.CalcUncertainty, cid),
        "changes": list(
            session.scalars(
                select(models.CalcChange)
                .where(models.CalcChange.calc_id == cid)
                .order_by(models.CalcChange.ordinal)
            ).all()
        ),
        "sources": list(
            session.scalars(
                select(models.CalcSource)
                .where(models.CalcSource.calc_id == cid)
                .order_by(models.CalcSource.ordinal)
            ).all()
        ),
        "input_aoi": list(
            session.scalars(
                select(models.CalcInputAoi)
                .where(models.CalcInputAoi.calc_id == cid)
                .order_by(models.CalcInputAoi.ordinal)
            ).all()
        ),
        "warnings": list(
            session.scalars(
                select(models.CalcWarning)
                .where(models.CalcWarning.calc_id == cid)
                .order_by(models.CalcWarning.ordinal)
            ).all()
        ),
    }


def _rows_complete(expected: dict, children: dict[str, Any]) -> bool:
    """Сверяет заполненность дочерних строк с ожидаемым набором из снапшота."""
    if expected["stock"] is not None and children["stock"] is None:
        return False
    if expected["units"] is not None and children["units"] is None:
        return False
    if expected["uncertainty"] is not None and children["uncertainty"] is None:
        return False

    pairs = (
        ("stock_by_aoi", children["stock_by_aoi"]),
        ("yearly", children["yearly"]),
        ("changes", children["changes"]),
        ("sources", children["sources"]),
        ("input_aoi", children["input_aoi"]),
        ("warnings", children["warnings"]),
    )
    for key, actual in pairs:
        if len(actual) < len(expected[key]):
            return False
    return True


def is_complete_rows(session: Session, calc_id: str) -> bool:
    """Полна ли нормализация расчёта.

    Требования: есть шапка, заполнен ``normalized_at`` и все дочерние строки,
    которые были в снапшоте ``report_json``. Если снапшота нет/он битый,
    достаточно шапки с ``normalized_at``.
    """
    header = session.get(models.Calc, str(calc_id))
    if header is None or header.normalized_at is None:
        return False

    snapshot = _json_loads(header.report_json, default=None)
    if not isinstance(snapshot, dict):
        return True
    return _rows_complete(report_to_rows(snapshot), _load_children(session, str(calc_id)))


def _build_stock(row: models.CalcStock, by_aoi: list[models.CalcStockByAoi]) -> dict:
    """Восстанавливает блок ``stock`` из строк."""
    return {
        "current_tc_ha": row.current_tc_ha,
        "year": row.year,
        "pool": row.pool,
        "total_tc": row.total_tc,
        "by_aoi": [
            {
                "aoi_id": item.aoi_id,
                "current_tc_ha": item.current_tc_ha,
                "area_ha": item.area_ha,
                "total_tc": item.total_tc,
            }
            for item in by_aoi
        ],
        "suitable_area_ha": row.suitable_area_ha,
        "suitable_data_share": row.suitable_data_share,
    }


def _build_units(row: models.CalcUnits) -> dict:
    """Восстанавливает блок ``units`` из строки."""
    return {field: getattr(row, field) for field in _UNITS_FIELDS}


def _build_uncertainty(row: models.CalcUncertainty) -> dict:
    """Восстанавливает блок ``uncertainty`` из строки."""
    return {
        "lower": row.lower,
        "upper": row.upper,
        "label": row.label,
        "is_scenario": row.is_scenario,
        "unit": row.unit,
    }


def _build_change(row: models.CalcChange) -> dict:
    """Восстанавливает одну GeoJSON-фичу изменения из строки."""
    return {
        "type": "Feature",
        "geometry": _json_loads(row.geometry_json, default=None),
        "properties": {
            "area_ha": row.area_ha,
            "date_min": row.date_min,
            "date_max": row.date_max,
            "delta_c_tc": row.delta_c_tc,
            "share_of_total": row.share_of_total,
            "cause_status": row.cause_status,
            "evidence": _json_loads(row.evidence_json, default=[]),
        },
    }


def _build_source(row: models.CalcSource) -> dict:
    """Восстанавливает один источник из строки."""
    return {
        "name": row.name,
        "version": row.version,
        "sha256": row.sha256,
        "date": row.date,
        "uri": row.uri,
    }


def _build_report(
    header: models.Calc,
    children: dict[str, Any],
    snapshot: dict,
) -> dict:
    """Собирает отчёт из шапки и дочерних строк по форме снапшота."""
    # input: обязательный блок (по нему считается хеш входа).
    input_info: dict[str, Any] = {
        "aoi_ids": [row.aoi_id for row in children["input_aoi"]],
        "area_ha": header.area_ha,
        "year_start": header.year_start,
        "year_end": header.year_end,
        "geometry": _json_loads(header.input_geometry_json, default=None),
    }

    report: dict[str, Any] = {
        "calc_id": header.calc_id,
        "status": header.status,
        "status_reason": header.status_reason,
        "input": input_info,
        "schema_version": header.schema_version,
    }

    # Набор необязательных блоков определяется снапшотом: значения — из таблиц.
    def _mode(key: str, has_rows: bool) -> str:
        """``build`` — собрать из строк, ``null`` — поля не было данных, ``omit``."""
        if has_rows:
            return "build"
        if key in snapshot:
            return "build" if snapshot.get(key) is not None else "null"
        return "omit"

    stock_mode = _mode("stock", children["stock"] is not None)
    if stock_mode != "omit":
        report["stock"] = (
            _build_stock(children["stock"], children["stock_by_aoi"])
            if stock_mode == "build"
            else None
        )

    uncertainty_mode = _mode("uncertainty", children["uncertainty"] is not None)
    if uncertainty_mode != "omit":
        report["uncertainty"] = (
            _build_uncertainty(children["uncertainty"])
            if uncertainty_mode == "build"
            else None
        )

    units_mode = _mode("units", children["units"] is not None)
    if units_mode != "omit":
        report["units"] = (
            _build_units(children["units"]) if units_mode == "build" else None
        )

    yearly_mode = _mode("yearly", bool(children["yearly"]))
    if yearly_mode != "omit":
        report["yearly"] = (
            {
                "points": [
                    {
                        "year": point.year,
                        "stock_tc_ha": point.stock_tc_ha,
                        "delta_tc_ha": point.delta_tc_ha,
                        "emissions_t_co2e": point.emissions_t_co2e,
                    }
                    for point in children["yearly"]
                ],
                "cumulative_delta_tc_ha": header.cumulative_delta_tc_ha,
                "cumulative_emissions_t_co2e": (
                    header.cumulative_emissions_t_co2e
                ),
            }
            if yearly_mode == "build"
            else None
        )

    changes_mode = _mode("changes_geojson", bool(children["changes"]))
    if changes_mode != "omit":
        report["changes_geojson"] = (
            {
                "type": "FeatureCollection",
                "features": [_build_change(row) for row in children["changes"]],
            }
            if changes_mode == "build"
            else None
        )

    sources_mode = _mode("sources", bool(children["sources"]))
    if sources_mode != "omit":
        report["sources"] = (
            [_build_source(row) for row in children["sources"]]
            if sources_mode == "build"
            else None
        )

    has_dates = any(
        value is not None
        for value in (
            header.computed_at,
            header.history_start_year,
            header.history_end_year,
            header.scenario_end_year,
        )
    )
    dates_mode = _mode("dates", has_dates)
    if dates_mode != "omit":
        report["dates"] = (
            {
                "computed_at": header.computed_at,
                "history_start_year": header.history_start_year,
                "history_end_year": header.history_end_year,
                "scenario_end_year": header.scenario_end_year,
            }
            if dates_mode == "build"
            else None
        )

    params_mode = _mode("params", header.params_json is not None)
    if params_mode != "omit":
        report["params"] = (
            _json_loads(header.params_json, default=None)
            if params_mode == "build"
            else None
        )

    methodology_mode = _mode("methodology", header.methodology_json is not None)
    if methodology_mode != "omit":
        report["methodology"] = (
            _json_loads(header.methodology_json, default=None)
            if methodology_mode == "build"
            else None
        )

    warnings_mode = _mode("warnings", bool(children["warnings"]))
    if warnings_mode != "omit":
        report["warnings"] = (
            [row.text for row in children["warnings"]]
            if warnings_mode == "build"
            else None
        )

    return report


def read_report_dict(session: Session, calc_id: str) -> dict | None:
    """Собирает отчёт из нормализованных таблиц (или ``None`` при неполноте).

    Порядок массивов (``sources``, ``changes_geojson.features``, ``warnings``,
    ``input.aoi_ids``, ``stock.by_aoi``) задаётся ``ordinal`` при записи и
    восстанавливается при чтении.
    """
    cid = str(calc_id)
    header = session.get(models.Calc, cid)
    if header is None or header.normalized_at is None:
        return None

    snapshot = _json_loads(header.report_json, default=None)
    snapshot = snapshot if isinstance(snapshot, dict) else {}

    children = _load_children(session, cid)
    if snapshot and not _rows_complete(report_to_rows(snapshot), children):
        return None
    return _build_report(header, children, snapshot)


__all__ = [
    "is_complete_rows",
    "read_report_dict",
    "report_to_rows",
    "write_report_rows",
]

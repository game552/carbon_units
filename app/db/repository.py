"""Репозиторий слоя персистентности (срез S9).

Функции принимают необязательную ``session``. Если сессия передана (тесты,
сервисный слой), её жизненным циклом управляет вызывающий код; если нет —
функция открывает сессию от движка по умолчанию. Записывающие операции
коммитят собственную сессию, read-only операции — нет.

JSON-поля (``source_ids``, ``report_json``) хранятся в БД как ``TEXT`` и
конвертируются на границе репозитория.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import re
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any, Iterator
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, defer

from app.db import models, normalize
from app.db.session import get_default_session_factory

# Допустимые статусы расчёта. ``None`` нормализуется в ``failed``.
ALLOWED_STATUSES = frozenset({"ok", "partial", "failed"})

# Ранг статуса: новый отчёт перекрывает сохранённый, только если ранг выше.
_STATUS_RANK = {"failed": 0, "partial": 1, "ok": 2}

# Каталог данных по умолчанию: app/db -> app/data.
DEFAULT_DATA_DIR = Path(__file__).resolve().parents[2] / "app" / "data"

# Файлы справочников: ключ — вид набора, значение — путь относительно data_dir.
REFERENCE_FILES: dict[str, str] = {
    "aoi": "areas.csv",
    "geometry": "areas.geojson",
    "sources": "sources.csv",
    "parameters": "methodology/parameters.csv",
    "baseline": "methodology/baseline.csv",
    "catalog": "file_catalog.csv",
}


class ReferenceDataError(RuntimeError):
    """Ошибка чтения или импорта справочников из ``app/data``."""


class CalcConflict(ValueError):
    """``calc_id`` уже занят расчётом с другим ``input_hash``."""


@contextmanager
def _session_scope(
    session: Session | None, *, write: bool = True
) -> Iterator[tuple[Session, bool]]:
    """Отдаёт сессию и признак «владеем ли мы ей».

    Собственная сессия коммитится только для записывающих операций
    (``write=True``); для чтения транзакция закрывается откатом.
    """
    if session is not None:
        yield session, False
        return
    owned = get_default_session_factory()()
    try:
        yield owned, True
        if write:
            owned.commit()
        else:
            owned.rollback()
    except Exception:
        owned.rollback()
        raise
    finally:
        owned.close()


# ------------------------------- JSON-хелперы -------------------------------

# Канонический JSON — один на слой БД (см. :mod:`app.db.normalize`).
_json_dumps = normalize.json_dumps
_json_loads = normalize.json_loads
_canonical_json = normalize.json_dumps


def _dict_or_empty(value: Any) -> dict:
    """Словарь или пустой словарь.

    ``report_json`` может содержать валидный JSON, который не является
    объектом (``"[1]"``, ``"42"``); такой снапшот не должен ронять чтение
    истории — он просто не даёт данных.
    """
    return value if isinstance(value, dict) else {}


# ------------------------------ расчёты ------------------------------

def _is_empty(value: Any) -> bool:
    """``None``, пустая строка и пустой контейнер считаются отсутствием данных."""
    if value is None or value == "":
        return True
    if isinstance(value, (dict, list, tuple, set)):
        return len(value) == 0
    return False


def _normalize_sources(sources: Any) -> list[dict] | None:
    """Провенанс источников: только name/version/sha256, канонический порядок."""
    if _is_empty(sources):
        return None
    if not isinstance(sources, Iterable) or isinstance(sources, (str, bytes)):
        raise ValueError("sources должен быть списком объектов провенанса")
    normalized: list[dict] = []
    for item in sources:
        if not isinstance(item, dict):
            raise ValueError("каждый элемент sources должен быть объектом")
        normalized.append({key: item.get(key) for key in ("name", "version", "sha256")})
    # Порядок источников в отчёте не должен влиять на хеш.
    normalized.sort(key=_canonical_json)
    return normalized


def _session_filter(column: Any, session_hash: str | None) -> Any:
    """Условие видимости записей сессии (старые строки без сессии скрыты)."""
    if session_hash is None:
        return None
    return column == session_hash


def compute_input_hash(
    report: dict, fingerprint: Any = None, session_hash: str | None = None
) -> str:
    """SHA-256 от канонического JSON входа, параметров, версии схемы и провенанса.

    В хеш входят именно входные данные расчёта, а не служебные поля
    (``calc_id``, ``dates``): тот же вход с теми же параметрами и тем же
    провенансом даёт тот же хеш, что и обеспечивает идемпотентность.

    Провенанс берётся из ``report["sources"]`` (name/version/sha256). Если
    блока ``sources`` нет — используется аргумент ``fingerprint`` (например,
    отпечаток версий baseline/parameters методики).
    """
    core = {key: report.get(key) for key in ("input", "params", "schema_version")}
    missing = [key for key, value in core.items() if _is_empty(value)]
    if missing:
        raise ValueError(
            "нельзя хешировать расчёт без обязательных полей: " + ", ".join(missing)
        )

    sources = _normalize_sources(report.get("sources"))
    if sources is not None:
        provenance: dict[str, Any] = {"sources": sources}
    else:
        provenance = {"fingerprint": fingerprint}

    payload = {**core, "provenance": provenance}
    if session_hash is not None:
        payload["session_hash"] = session_hash
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _normalize_status(report: dict) -> str:
    """Статус отчёта: ``None`` -> ``failed``, допустимы ok|partial|failed."""
    status = report.get("status")
    if status is None:
        return "failed"
    if not isinstance(status, str) or status not in ALLOWED_STATUSES:
        raise ValueError(
            f"недопустимый статус расчёта: {status!r}; "
            f"ожидается одно из {sorted(ALLOWED_STATUSES)}"
        )
    return status


def _as_calc_id(value: Any) -> str:
    """calc_id строкой (UUID приводится к каноническому виду)."""
    if value is None:
        return str(uuid4())
    if isinstance(value, UUID):
        return str(value)
    return str(value)


def _apply_existing(
    existing: models.CalcResult,
    status: str,
    report: dict,
    input_hash: str,
    session: Session,
) -> str:
    """Политика для найденной записи: статус обновляется только вверх.

    Ранг ``failed < partial < ok``: ``failed`` перекрывается ``partial``/``ok``,
    ``partial`` — ``ok``. При этом шапка и дочерние строки нормализованного
    отчёта перезаписываются новым отчётом (``created_at`` сохраняется).
    Повтор с тем же или меньшим статусом ничего не меняет.

    Возвращает ``calc_id`` существующей записи (идемпотентность).
    """
    if _STATUS_RANK[status] > _STATUS_RANK.get(existing.status, -1):
        # Снапшот должен ссылаться на фактический ``calc_id`` строки, иначе
        # fallback вернёт чужой идентификатор из нового отчёта.
        snapshot = dict(report)
        snapshot["calc_id"] = existing.calc_id
        normalize.write_report_rows(
            session, snapshot, existing.calc_id, input_hash
        )
        # Шапка обновлена через Core — ORM-объект в identity map устарел.
        session.expire(existing)
    return existing.calc_id


def save_calc(
    report: dict,
    session: Session | None = None,
    fingerprint: Any = None,
    session_hash: str | None = None,
) -> str:
    """Сохраняет отчёт расчёта и возвращает ``calc_id``.

    Политика:
    - запись с тем же ``input_hash`` уже есть — новая не создаётся; если
      новый статус выше сохранённого (``failed < partial < ok``), шапка и
      нормализованные строки перезаписываются, ``calc_id`` сохраняется;
    - если новый статус не выше, возвращается ``calc_id`` существующей записи;
    - гонка вставок разрешается ``ON CONFLICT DO NOTHING`` + повторным
      чтением победителя по ``input_hash``; дочерние строки всегда относятся
      к фактическому ``calc_id``-победителю;
    - если ``calc_id`` из отчёта уже занят записью с другим ``input_hash``,
      поднимается :class:`CalcConflict`: чужую строку не перезаписываем;
    - если вставка не выполнена и ни по хешу, ни по PK строки нет, тоже
      поднимается :class:`CalcConflict`: тихий возврат выдал бы несохранённый
      отчёт за сохранённый.

    ``report_json`` пишется как снапшот отчёта; нормализованные строки —
    через :mod:`app.db.normalize` в той же транзакции.
    """
    status = _normalize_status(report)
    input_hash = compute_input_hash(
        report, fingerprint=fingerprint, session_hash=session_hash
    )

    with _session_scope(session) as (sess, _owned):
        existing = sess.scalar(
            select(models.CalcResult).where(models.CalcResult.input_hash == input_hash)
        )
        if existing is not None:
            return _apply_existing(existing, status, report, input_hash, sess)

        calc_id = _as_calc_id(report.get("calc_id"))
        header = dict(normalize.report_to_rows(report)["header"])
        header.update(
            calc_id=calc_id,
            input_hash=input_hash,
            session_hash=session_hash,
            normalized_at=models.utcnow(),
        )
        result = sess.execute(
            sqlite_insert(models.CalcResult)
            .values(**header)
            .on_conflict_do_nothing()
        )
        sess.flush()
        if (result.rowcount or 0) > 0:
            # Вставка удалась: дописываем дочерние строки и актуализируем шапку.
            normalize.write_report_rows(sess, report, calc_id, input_hash)
            return calc_id

        # Гонка: параллельный процесс уже вставил запись с тем же хешем.
        winner = sess.scalar(
            select(models.CalcResult).where(models.CalcResult.input_hash == input_hash)
        )
        if winner is not None:
            return _apply_existing(winner, status, report, input_hash, sess)

        # Конфликт по первичному ключу ``calc_id`` при другом хеше входа:
        # чужую запись не трогаем и не выдаём за результат этого расчёта.
        occupant = sess.get(models.CalcResult, calc_id)
        if occupant is not None:
            raise CalcConflict(
                f"calc_id {calc_id!r} уже занят расчётом с другим input_hash "
                f"({occupant.input_hash!r}); передан новый входной хеш {input_hash!r}"
            )

        # Вставка не прошла, но ни по хешу, ни по PK строки нет: состояние БД
        # рассогласовано. Молча вернуть ``calc_id`` нельзя — отчёт не сохранён.
        raise CalcConflict(
            f"не удалось сохранить расчёт {calc_id!r}: вставка не выполнена, "
            "а запись с таким input_hash/PK не найдена; повторите запрос"
        )


def get_calc(
    calc_id: str,
    session: Session | None = None,
    session_hash: str | None = None,
) -> dict | None:
    """Читает сохранённый расчёт по ``calc_id`` (или ``None``).

    Сначала отчёт собирается из нормализованных таблиц; если нормализация
    неполная (``normalized_at`` пуст или не хватает строк), используется
    снапшот ``report_json``. С ``session_hash`` чужие расчёты не видны.
    """
    with _session_scope(session, write=False) as (sess, _owned):
        cid = str(calc_id)
        row = sess.get(models.CalcResult, cid)
        if row is None:
            return None
        if session_hash is not None and row.session_hash != session_hash:
            return None
        report = normalize.read_report_dict(sess, cid)
        return _calc_row_to_dict(row, report=report)


def find_by_input_hash(input_hash: str, session: Session | None = None) -> str | None:
    """``calc_id`` расчёта с тем же хешем входа (или ``None``)."""
    with _session_scope(session, write=False) as (sess, _owned):
        return sess.scalar(
            select(models.CalcResult.calc_id).where(
                models.CalcResult.input_hash == input_hash
            )
        )


def list_calcs(
    limit: int = 50,
    offset: int = 0,
    status: str | None = None,
    session: Session | None = None,
    session_hash: str | None = None,
) -> tuple[list[dict], int]:
    """Страница истории расчётов и общее число записей.

    Новые записи сверху (``created_at DESC``, затем ``calc_id``), чтобы
    порядок был стабильным при одинаковых метках времени. ``status``
    фильтрует по ``ok|partial|failed``; недопустимый статус — ``ValueError``.

    Сводка собирается из ``calc`` + ``calc_input_aoi`` + ``calc_units``
    без запросов на каждую строку (фиксированное число SQL на страницу).
    """
    if limit <= 0:
        raise ValueError("limit должен быть положительным")
    if offset < 0:
        raise ValueError("offset не может быть отрицательным")
    if status is not None and status not in ALLOWED_STATUSES:
        raise ValueError(f"недопустимый статус: {status!r}")

    with _session_scope(session, write=False) as (sess, _owned):
        stmt = select(models.CalcResult).options(
            defer(models.CalcResult.report_json)
        )
        count_stmt = select(func.count()).select_from(models.CalcResult)
        if status is not None:
            stmt = stmt.where(models.CalcResult.status == status)
            count_stmt = count_stmt.where(models.CalcResult.status == status)
        owner_filter = _session_filter(models.CalcResult.session_hash, session_hash)
        if owner_filter is not None:
            stmt = stmt.where(owner_filter)
            count_stmt = count_stmt.where(owner_filter)
        stmt = (
            stmt.order_by(
                models.CalcResult.created_at.desc(),
                models.CalcResult.calc_id.desc(),
            )
            .limit(limit)
            .offset(offset)
        )
        rows = list(sess.scalars(stmt).all())
        total = sess.scalar(count_stmt) or 0

        calc_ids = [row.calc_id for row in rows]
        input_aoi: dict[str, list[str]] = {}
        units: dict[str, models.CalcUnits] = {}
        if calc_ids:
            for row in sess.execute(
                select(models.CalcInputAoi.calc_id, models.CalcInputAoi.aoi_id)
                .where(models.CalcInputAoi.calc_id.in_(calc_ids))
                .order_by(models.CalcInputAoi.calc_id, models.CalcInputAoi.ordinal)
            ):
                input_aoi.setdefault(row.calc_id, []).append(row.aoi_id)
            for unit in sess.scalars(
                select(models.CalcUnits).where(models.CalcUnits.calc_id.in_(calc_ids))
            ).all():
                units[unit.calc_id] = unit

        # Карточки собираются внутри сессии: после закрытия строки невалидны.
        items = [
            _calc_summary_dict(
                row,
                aoi_ids=input_aoi.get(row.calc_id),
                units_row=units.get(row.calc_id),
            )
            for row in rows
        ]
    return items, int(total)


def _calc_summary_dict(
    row: models.CalcResult,
    aoi_ids: list[str] | None,
    units_row: models.CalcUnits | None,
) -> dict:
    """Краткая карточка расчёта в форме, ожидаемой ``routes/history.py``.

    ``input`` и ``units`` собираются из нормализованных строк; если строк нет
    (расчёт сохранён старой версией), значения берутся из снапшота.
    """
    snapshot: dict = {}
    if aoi_ids is None or units_row is None:
        # Валидный JSON не обязан быть объектом (``"[1]"``/``"42"``):
        # без словаря снапшот просто не даёт данных.
        snapshot = _dict_or_empty(_json_loads(row.report_json, default={}))
    if aoi_ids is None:
        snapshot_input = _dict_or_empty(snapshot.get("input"))
        aoi_ids = list(snapshot_input.get("aoi_ids") or [])

    potential_units = units_row.potential_units if units_row is not None else None
    if potential_units is None:
        snapshot_units = _dict_or_empty(snapshot.get("units"))
        potential_units = snapshot_units.get("potential_units")

    return {
        "calc_id": row.calc_id,
        "status": row.status,
        "status_reason": row.status_reason,
        "input_hash": row.input_hash,
        "report": {
            "input": {
                "aoi_ids": aoi_ids,
                "area_ha": row.area_ha,
                "year_start": row.year_start,
                "year_end": row.year_end,
            },
            "units": {"potential_units": int(potential_units or 0)},
        },
        "created_at": row.created_at,
    }


def _calc_row_to_dict(
    row: models.CalcResult | None, report: dict | None = None
) -> dict | None:
    """ORM-строка расчёта -> словарь для сервисного слоя.

    ``report`` передаётся, если отчёт уже собран из нормализованных таблиц;
    иначе используется снапшот ``report_json``.
    """
    if row is None:
        return None
    if report is None:
        report = _json_loads(row.report_json, default={})
    # Отчёт по контракту — объект; валидный не-объект JSON не должен
    # превращаться в список/число в ответе сервисного слоя.
    report = _dict_or_empty(report)
    return {
        "calc_id": row.calc_id,
        "status": row.status,
        "status_reason": row.status_reason,
        "input_hash": row.input_hash,
        "report": report,
        "created_at": row.created_at,
    }


# --------------------------- загрузка из БД ---------------------------

def load_parameters(session: Session | None = None) -> dict[str, str]:
    """Параметры методики из БД: ``{parameter: сырое значение}``."""
    with _session_scope(session, write=False) as (sess, _owned):
        rows = sess.scalars(
            select(models.Parameter).order_by(models.Parameter.parameter)
        ).all()
        return {row.parameter: row.value for row in rows}


def load_aois(session: Session | None = None) -> list[dict]:
    """Участки AOI из БД (включая распознанную геометрию).

    ``geometry`` — словарь GeoJSON (или ``None``); исходный текст доступен
    в ``geometry_geojson``.
    """
    with _session_scope(session, write=False) as (sess, _owned):
        rows = sess.scalars(select(models.Aoi).order_by(models.Aoi.aoi_id)).all()
        return [_aoi_row_to_dict(row) for row in rows]


def load_sources(session: Session | None = None) -> list[dict]:
    """Источники данных/методик из БД (в порядке ``source_id``)."""
    with _session_scope(session, write=False) as (sess, _owned):
        rows = sess.scalars(select(models.Source).order_by(models.Source.source_id)).all()
        return [_source_row_to_dict(row) for row in rows]


def load_catalog_records(session: Session | None = None) -> list[dict]:
    """Записи каталога файлов с распознанными JSON-полями."""
    with _session_scope(session, write=False) as (sess, _owned):
        rows = sess.scalars(
            select(models.Catalog).order_by(models.Catalog.relative_path)
        ).all()
        return [_catalog_row_to_dict(row) for row in rows]


def _aoi_row_to_dict(row: models.Aoi) -> dict:
    """ORM-строка участка -> словарь (геометрия — распознанный GeoJSON)."""
    return {
        "aoi_id": row.aoi_id,
        "name": row.name,
        "description": row.description,
        "region": row.region,
        "analysis_start_year": row.analysis_start_year,
        "analysis_end_year": row.analysis_end_year,
        "area_ha": row.area_ha,
        "selection_role": row.selection_role,
        "project_status": row.project_status,
        "stand_age": row.stand_age,
        "dominant_species": row.dominant_species,
        "site_class": row.site_class,
        "bbox_west": row.bbox_west,
        "bbox_south": row.bbox_south,
        "bbox_east": row.bbox_east,
        "bbox_north": row.bbox_north,
        "baseline_id": row.baseline_id,
        "geometry_geojson": row.geometry_geojson,
        "geometry": _maybe_json(row.geometry_geojson),
        "created_at": row.created_at,
    }


def _source_row_to_dict(row: models.Source) -> dict:
    """ORM-строка источника -> словарь."""
    return {
        "source_id": row.source_id,
        "product": row.product,
        "version": row.version,
        "kind": row.kind,
        "primary_url": row.primary_url,
        "doi": row.doi,
        "license_url": row.license_url,
        "redistribution_basis": row.redistribution_basis,
        "required_attribution": row.required_attribution,
        "access_date": row.access_date,
        "limitations": row.limitations,
    }


def _catalog_row_to_dict(row: models.Catalog) -> dict:
    """ORM-строка каталога -> словарь с распознанными JSON-полями."""
    return {
        "relative_path": row.relative_path,
        "aoi_id": row.aoi_id,
        "source_ids": _parse_id_list(row.source_ids) or [],
        "product_version": row.product_version,
        "observation_or_scenario_period": row.observation_or_scenario_period,
        "data_kind": row.data_kind,
        "bands_or_fields": _maybe_json(row.bands_or_fields),
        "units": row.units,
        "scale_and_offset": row.scale_and_offset,
        "dtype": row.dtype,
        "shape_rows_cols_bands": row.shape_rows_cols_bands,
        "crs": row.crs,
        "pixel_size_native_units": row.pixel_size_native_units,
        "nodata": row.nodata,
        "processing": row.processing,
        "original_urls_or_inputs": _maybe_json(row.original_urls_or_inputs),
        "license_source_ids": row.license_source_ids,
        "retrieved_or_created_date": row.retrieved_or_created_date,
        "sha256": row.sha256,
        "size_bytes": row.size_bytes,
    }


def load_baseline(
    session: Session | None = None,
    aoi_id: str | None = None,
    pool: str | None = None,
) -> list[dict]:
    """Строки базовой линии из БД (с фильтрами по участку и пулу).

    Референсные годы/средние возвращаются отдельными полями.
    """
    stmt = select(models.Baseline).order_by(
        models.Baseline.aoi_id,
        models.Baseline.pool,
        models.Baseline.year_start,
    )
    if aoi_id is not None:
        stmt = stmt.where(models.Baseline.aoi_id == aoi_id)
    if pool is not None:
        stmt = stmt.where(models.Baseline.pool == pool)
    with _session_scope(session, write=False) as (sess, _owned):
        rows = sess.scalars(stmt).all()
        return [_baseline_row_to_dict(row) for row in rows]


def _baseline_row_to_dict(row: models.Baseline) -> dict:
    """ORM-строка базовой линии -> словарь."""
    return {
        "id": row.id,
        "baseline_id": row.baseline_id,
        "aoi_id": row.aoi_id,
        "pool": row.pool,
        "year_start": row.year_start,
        "year_end": row.year_end,
        "stock_start_tc_ha": row.stock_start_tc_ha,
        "stock_end_tc_ha": row.stock_end_tc_ha,
        "rate_tc_ha_yr": row.rate_tc_ha_yr,
        "reference_mean_start_year": row.reference_mean_start_year,
        "reference_mean_start_tc_ha": row.reference_mean_start_tc_ha,
        "reference_mean_end_year": row.reference_mean_end_year,
        "reference_mean_end_tc_ha": row.reference_mean_end_tc_ha,
        "baseline_delta_tc_ha": row.baseline_delta_tc_ha,
        "history_product": row.history_product,
        "clipped_at_zero": row.clipped_at_zero,
        "kind": row.kind,
        "source_start": row.source_start,
        "source_end": row.source_end,
    }


# ----------------------- нормализация значений CSV -----------------------

# Колонки со средними ``reference_mean_<год>_tc_ha`` в baseline.csv.
_REFERENCE_MEAN_RE = re.compile(r"^reference_mean_(\d{4})_tc_ha$")

# Колонки источников и параметров, переносимые из CSV как есть.
_SOURCE_COLUMNS = (
    "product",
    "version",
    "kind",
    "primary_url",
    "doi",
    "license_url",
    "redistribution_basis",
    "required_attribution",
    "access_date",
    "limitations",
)
_PARAMETER_COLUMNS = ("value", "unit", "kind", "source_id", "locator", "applicability")

# Поля каталога, которые в CSV/БД хранятся как JSON-текст.
_CATALOG_JSON_TEXT_FIELDS = ("bands_or_fields", "original_urls_or_inputs")


def _clean(value: Any) -> Any:
    """Строка без внешних пробелов; пустая строка -> ``None``."""
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        return text or None
    return value


def _to_int(value: Any) -> int | None:
    """Целое из строки/числа; пустое или некорректное значение -> ``None``."""
    text = _clean(value)
    if text is None:
        return None
    try:
        return int(text)
    except (TypeError, ValueError):
        try:
            return int(float(text))
        except (TypeError, ValueError):
            return None


def _to_float(value: Any) -> float | None:
    """Число с плавающей точкой; пустое или некорректное значение -> ``None``."""
    text = _clean(value)
    if text is None:
        return None
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def _to_bool(value: Any) -> bool | None:
    """Булево значение из CSV (``true/false``, ``1/0``, ``да/нет``)."""
    text = _clean(value)
    if text is None:
        return None
    if isinstance(text, bool):
        return text
    if isinstance(text, (int, float)):
        return bool(text)
    return str(text).strip().lower() in {"true", "1", "yes", "y", "да"}


def _to_nodata(value: Any) -> float | None:
    """Nodata-значение: ``None``/``NaN``/пустая строка -> ``None``."""
    text = _clean(value)
    if text is None:
        return None
    if isinstance(text, str) and text.lower() in {"none", "nan", "null"}:
        return None
    number = _to_float(text)
    if number is None or math.isnan(number):
        return None
    return number


def _maybe_json(value: Any) -> Any:
    """Разбирает JSON-текст; не-JSON строка возвращается как есть."""
    if value is None:
        return None
    if not isinstance(value, str):
        return value
    text = value.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return value


def _json_text(value: Any) -> str | None:
    """Канонический JSON-текст для полей-списков/объектов (или ``None``)."""
    if value is None:
        return None
    if not isinstance(value, str):
        return _json_dumps(value)
    text = value.strip()
    if not text:
        return None
    parsed = _maybe_json(text)
    if isinstance(parsed, (list, dict)):
        return _json_dumps(parsed)
    return text


def _parse_id_list(value: Any) -> list[str] | None:
    """Список идентификаторов из JSON-массива или строки через ``;``/``,``."""
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        items = [str(item).strip() for item in value]
        return [item for item in items if item] or None
    if not isinstance(value, str):
        return [str(value)]
    text = value.strip()
    if not text:
        return None
    if text.startswith("["):
        parsed = _maybe_json(text)
        if isinstance(parsed, list):
            items = [str(item).strip() for item in parsed]
            return [item for item in items if item] or None
    items = [item.strip() for item in re.split(r"[;,]", text)]
    return [item for item in items if item] or None


def _first_number(value: Any) -> float | None:
    """Первое число из JSON-массива вида ``[20.0, 20.0]`` (пиксельный размер)."""
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return None if math.isnan(value) else float(value)
    text = str(value).strip()
    if not text:
        return None
    if text.startswith("["):
        parsed = _maybe_json(text)
        if isinstance(parsed, list):
            for item in parsed:
                number = _to_float(item)
                if number is not None and not math.isnan(number):
                    return number
            return None
    return _to_float(text)


# ----------------------- нормализация строк baseline -----------------------

def _normalize_baseline_row(row: dict) -> dict:
    """Строка baseline (CSV или уже разложенная) -> колонки модели.

    Колонки ``reference_mean_<год>_tc_ha`` (ровно две) раскладываются в
    ``reference_mean_start/end_year`` и ``reference_mean_start/end_tc_ha``.
    """
    means: dict[int, float] = {}
    for key, value in row.items():
        match = _REFERENCE_MEAN_RE.match(key)
        if match and _clean(value) is not None:
            number = _to_float(value)
            if number is not None:
                means[int(match.group(1))] = number

    if means:
        if len(means) != 2:
            raise ReferenceDataError(
                "ожидались ровно две колонки reference_mean_<год>_tc_ha; "
                f"получено {len(means)} для AOI {row.get('aoi_id')!r}"
            )
        start_year, end_year = sorted(means)
        start_value, end_value = means[start_year], means[end_year]
    else:
        start_year = _to_int(row.get("reference_mean_start_year"))
        start_value = _to_float(row.get("reference_mean_start_tc_ha"))
        end_year = _to_int(row.get("reference_mean_end_year"))
        end_value = _to_float(row.get("reference_mean_end_tc_ha"))

    normalized = {
        "baseline_id": _clean(row.get("baseline_id")),
        "aoi_id": _clean(row.get("aoi_id")),
        "pool": _clean(row.get("pool")) or "AGB",
        "year_start": _to_int(row.get("year_start")),
        "year_end": _to_int(row.get("year_end")),
        "stock_start_tc_ha": _to_float(
            row.get("stock_start_tc_ha", row.get("baseline_stock_start_tc_ha"))
        ),
        "stock_end_tc_ha": _to_float(
            row.get("stock_end_tc_ha", row.get("baseline_stock_end_tc_ha"))
        ),
        "rate_tc_ha_yr": _to_float(
            row.get("rate_tc_ha_yr", row.get("historical_rate_tc_ha_yr"))
        ),
        "reference_mean_start_year": start_year,
        "reference_mean_start_tc_ha": start_value,
        "reference_mean_end_year": end_year,
        "reference_mean_end_tc_ha": end_value,
        "baseline_delta_tc_ha": _to_float(row.get("baseline_delta_tc_ha")),
        "history_product": _clean(row.get("history_product")),
        "clipped_at_zero": _to_bool(row.get("clipped_at_zero")),
        "kind": _clean(row.get("kind")),
        "source_start": _clean(row.get("source_start")),
        "source_end": _clean(row.get("source_end")),
    }
    if not normalized["aoi_id"]:
        raise ReferenceDataError("в строке baseline отсутствует aoi_id")
    if normalized["year_start"] is None or normalized["year_end"] is None:
        raise ReferenceDataError(
            f"в строке baseline AOI {normalized['aoi_id']!r} нет year_start/year_end"
        )
    return normalized


def _normalize_catalog_row(row: dict) -> dict:
    """Каталог: JSON-поля приводятся к тексту, числа — к своим типам."""
    out = dict(row)
    # Пустой ``aoi_id`` в CSV — это отсутствие привязки, а не ссылка на ''.
    if "aoi_id" in out:
        out["aoi_id"] = _clean(out["aoi_id"])
    if "source_ids" in out:
        out["source_ids"] = _parse_id_list(out["source_ids"])
    for field in _CATALOG_JSON_TEXT_FIELDS:
        if field in out:
            out[field] = _json_text(out[field])
    if "pixel_size_native_units" in out:
        out["pixel_size_native_units"] = _first_number(out["pixel_size_native_units"])
    if "nodata" in out:
        out["nodata"] = _to_nodata(out["nodata"])
    if "size_bytes" in out:
        out["size_bytes"] = _to_int(out["size_bytes"])
    return out


# ------------------------------ upsert ------------------------------

def _upsert(
    model: type,
    rows: Iterable[dict],
    conflict_cols: list[str],
    json_fields: dict[str, str],
    session: Session | None,
) -> int:
    """Upsert через SQLite ``ON CONFLICT DO UPDATE``; возвращает число строк.

    ``json_fields`` сопоставляет ключ словаря с именем колонки, в которую он
    сериализуется как JSON (например, ``source_ids`` -> ``source_ids``).
    Уже готовые строки не перекодируются — это позволяет передавать как
    Python-объекты, так и заранее сериализованный текст.
    Все строки одного вызова обязаны иметь одинаковый набор ключей: колонки
    для обновления определяются по первой строке, поэтому разнобой — ошибка.
    """
    raw_rows = list(rows)
    if not raw_rows:
        return 0

    key_sets = {frozenset(row) for row in raw_rows}
    if len(key_sets) > 1:
        raise ValueError(
            "строки одного upsert должны иметь одинаковый набор ключей; "
            f"получено вариантов: {len(key_sets)}"
        )

    prepared = [
        {
            json_fields.get(key, key): (
                _json_dumps(value)
                if key in json_fields and value is not None and not isinstance(value, str)
                else value
            )
            for key, value in row.items()
        }
        for row in raw_rows
    ]

    stmt = sqlite_insert(model).values(prepared)
    update_cols = {
        key: getattr(stmt.excluded, key)
        for key in prepared[0]
        if key not in conflict_cols
    }
    if update_cols:
        stmt = stmt.on_conflict_do_update(index_elements=conflict_cols, set_=update_cols)
    else:
        stmt = stmt.on_conflict_do_nothing(index_elements=conflict_cols)

    with _session_scope(session) as (sess, _owned):
        result = sess.execute(stmt)
        # Внешняя сессия: flush, чтобы изменения были видны до её commit.
        if not _owned:
            sess.flush()
        return result.rowcount or 0


def upsert_aoi(rows: Iterable[dict], session: Session | None = None) -> int:
    """Upsert участков по ``aoi_id`` (``geometry_geojson`` — GeoJSON)."""
    return _upsert(
        models.Aoi,
        rows,
        ["aoi_id"],
        {"geometry_geojson": "geometry_geojson"},
        session,
    )


def upsert_sources(rows: Iterable[dict], session: Session | None = None) -> int:
    """Upsert источников по ``source_id`` (``primary_url`` — обычная строка)."""
    return _upsert(models.Source, rows, ["source_id"], {}, session)


def upsert_parameters(rows: Iterable[dict], session: Session | None = None) -> int:
    """Upsert параметров по имени ``parameter``."""
    return _upsert(models.Parameter, rows, ["parameter"], {}, session)


def upsert_baseline(rows: Iterable[dict], session: Session | None = None) -> int:
    """Upsert базовой линии по ``(aoi_id, pool, year_start)``.

    Принимает как строки CSV (``reference_mean_<год>_tc_ha``,
    ``baseline_stock_*``, ``historical_rate_tc_ha_yr``), так и уже
    разложенные строки модели.
    """
    normalized = [_normalize_baseline_row(row) for row in rows]
    return _upsert(
        models.Baseline,
        normalized,
        ["aoi_id", "pool", "year_start"],
        {},
        session,
    )


def upsert_catalog(rows: Iterable[dict], session: Session | None = None) -> int:
    """Upsert каталога по ``relative_path`` (JSON-поля хранятся как текст)."""
    normalized = [_normalize_catalog_row(row) for row in rows]
    return _upsert(
        models.Catalog,
        normalized,
        ["relative_path"],
        {"source_ids": "source_ids"},
        session,
    )


def upsert_reference_import(
    rows: Iterable[dict], session: Session | None = None
) -> int:
    """Upsert журнала импорта справочников по ``relative_path``."""
    return _upsert(models.ReferenceImport, rows, ["relative_path"], {}, session)


# ------------------------- провенанс фрагментов -------------------------

# Уникальный ключ фрагмента: повторная запись обновляет строку.
_FRAGMENT_KEY = ("source_id", "tile_key", "role", "request_hash")

# Поля, которые можно записывать в ``data_fragment`` (без ``id``/``created_at``).
_FRAGMENT_FIELDS = (
    "source_id",
    "product",
    "role",
    "url",
    "tile_key",
    "bbox_west",
    "bbox_south",
    "bbox_east",
    "bbox_north",
    "crs",
    "resolution_m",
    "sha256",
    "size_bytes",
    "local_path",
    "status",
    "license_accepted",
    "request_hash",
)

_FRAGMENT_FLOAT_FIELDS = (
    "bbox_west",
    "bbox_south",
    "bbox_east",
    "bbox_north",
    "resolution_m",
)


def _parse_license_accepted(value: Any) -> bool:
    """Строгий разбор флага принятия лицензии.

    Принимает ``bool``, числа ``0``/``1`` и строки ``"true"``/``"false"``/
    ``"1"``/``"0"`` (без учёта регистра). Иначе — ``ValueError``: строки
    ``"false"``/``"0"`` не должны молча трактоваться как ``True``.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"true", "1"}:
            return True
        if text in {"false", "0"}:
            return False
    raise ValueError(
        f"недопустимое значение license_accepted: {value!r}; "
        "ожидается bool или строка 'true'/'false'/'1'/'0'"
    )


def _normalize_fragment_row(value: Mapping[str, Any]) -> dict:
    """Строка фрагмента: фильтр полей, проверка ключа и приведение типов."""
    unknown = set(value) - set(_FRAGMENT_FIELDS)
    if unknown:
        raise ValueError(
            "неизвестные поля фрагмента: " + ", ".join(sorted(unknown))
        )
    row = {field: value.get(field) for field in _FRAGMENT_FIELDS}
    for key in _FRAGMENT_KEY:
        if row[key] is None or str(row[key]).strip() == "":
            raise ValueError(f"во фрагменте отсутствует обязательное поле {key}")
        row[key] = str(row[key])

    for field in _FRAGMENT_FLOAT_FIELDS:
        if row[field] is not None:
            row[field] = float(row[field])
    if row["size_bytes"] is not None:
        row["size_bytes"] = int(row["size_bytes"])
    row["license_accepted"] = _parse_license_accepted(row["license_accepted"])
    if not row["status"]:
        row["status"] = "ok"
    return row


def _fragment_row_to_dict(row: models.DataFragment) -> dict:
    """ORM-строка фрагмента -> словарь (все поля таблицы)."""
    return {
        "id": row.id,
        "source_id": row.source_id,
        "product": row.product,
        "role": row.role,
        "url": row.url,
        "tile_key": row.tile_key,
        "bbox_west": row.bbox_west,
        "bbox_south": row.bbox_south,
        "bbox_east": row.bbox_east,
        "bbox_north": row.bbox_north,
        "crs": row.crs,
        "resolution_m": row.resolution_m,
        "sha256": row.sha256,
        "size_bytes": row.size_bytes,
        "local_path": row.local_path,
        "status": row.status,
        "license_accepted": row.license_accepted,
        "request_hash": row.request_hash,
        "created_at": row.created_at,
    }


def source_exists(source_id: str, session: Session | None = None) -> bool:
    """Есть ли источник в справочнике ``sources`` (FK для ``data_fragment``).

    ``data_fragment.source_id`` ссылается на ``sources.source_id``; писать
    провенанс без источника нельзя. Проверка не создаёт «фейковых» строк.
    """
    with _session_scope(session, write=False) as (sess, _owned):
        return sess.get(models.Source, source_id) is not None


def delete_data_fragments(
    request_hashes: Iterable[str], session: Session | None = None
) -> int:
    """Удаляет провенанс фрагментов для перечисленных ``request_hash``."""
    hashes = [str(value) for value in request_hashes if value]
    if not hashes:
        return 0
    with _session_scope(session) as (sess, _owned):
        result = sess.execute(
            delete(models.DataFragment).where(
                models.DataFragment.request_hash.in_(hashes)
            )
        )
        return int(result.rowcount or 0)


def upsert_data_fragment(
    fragment: Mapping[str, Any], session: Session | None = None
) -> dict:
    """Идемпотентно пишет фрагмент и возвращает сохранённую строку.

    Ключ идемпотентности — ``(source_id, tile_key, role, request_hash)``:
    при повторе поля обновляются, ``id`` и ``created_at`` сохраняются.

    При внешней сессии запись выполняется в **SAVEPOINT**: ошибка (например,
    FK на отсутствующий ``sources.source_id``) откатывает только вставку и не
    оставляет сессию в состоянии ``PendingRollback`` — после неё вызывающий
    код может сохранить отчёт и закоммитить.
    """
    row = _normalize_fragment_row(fragment)
    with _session_scope(session) as (sess, owned):
        stmt = sqlite_insert(models.DataFragment).values(**row)
        update_cols = {
            key: getattr(stmt.excluded, key)
            for key in row
            if key not in _FRAGMENT_KEY
        }
        stmt = stmt.on_conflict_do_update(
            index_elements=list(_FRAGMENT_KEY), set_=update_cols
        )
        if not owned:
            # Внешняя сессия: SAVEPOINT + flush, чтобы ошибка вставки не
            # «отравляла» всю транзакцию, а строка была видна до её commit.
            with sess.begin_nested():
                sess.execute(stmt)
                sess.flush()
        else:
            sess.execute(stmt)
    saved = get_data_fragment(
        row["source_id"],
        row["tile_key"],
        row["role"],
        row["request_hash"],
        session=session,
    )
    if saved is None:
        raise RuntimeError("фрагмент записан, но не читается по ключу")
    return saved


def get_data_fragment(
    source_id: str,
    tile_key: str,
    role: str,
    request_hash: str,
    session: Session | None = None,
) -> dict | None:
    """Фрагмент по уникальному ключу (или ``None``)."""
    with _session_scope(session, write=False) as (sess, _owned):
        row = sess.scalar(
            select(models.DataFragment).where(
                models.DataFragment.source_id == source_id,
                models.DataFragment.tile_key == tile_key,
                models.DataFragment.role == role,
                models.DataFragment.request_hash == request_hash,
            )
        )
        return None if row is None else _fragment_row_to_dict(row)


def list_data_fragments(
    source_id: str | None = None,
    tile_key: str | None = None,
    role: str | None = None,
    session: Session | None = None,
) -> list[dict]:
    """Список фрагментов (фильтры необязательны), порядок — по ``id``."""
    stmt = select(models.DataFragment).order_by(models.DataFragment.id)
    if source_id is not None:
        stmt = stmt.where(models.DataFragment.source_id == source_id)
    if tile_key is not None:
        stmt = stmt.where(models.DataFragment.tile_key == tile_key)
    if role is not None:
        stmt = stmt.where(models.DataFragment.role == role)
    with _session_scope(session, write=False) as (sess, _owned):
        return [_fragment_row_to_dict(row) for row in sess.scalars(stmt).all()]


# ----------------------- чтение справочников из файлов -----------------------

def _read_csv_rows(path: Path) -> list[dict[str, str]]:
    """Строки CSV с BOM-безопасным чтением; ошибка -> ``ReferenceDataError``."""
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            return [dict(row) for row in csv.DictReader(handle)]
    except OSError as exc:
        raise ReferenceDataError(f"не удалось прочитать {path}: {exc}") from exc
    except csv.Error as exc:
        raise ReferenceDataError(f"файл {path} не является корректным CSV: {exc}") from exc


def _file_sha256(path: Path) -> str:
    """SHA-256 файла (потоком, с кэшем по stat)."""
    from app.core.catalog import sha256_file

    return sha256_file(path)


def _load_geometry_by_aoi(path: Path) -> dict[str, dict]:
    """Геометрии участков из ``areas.geojson``: ``{aoi_id: geometry}``."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ReferenceDataError(f"не удалось прочитать {path}: {exc}") from exc
    except ValueError as exc:
        raise ReferenceDataError(f"файл {path} не является корректным JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ReferenceDataError(f"ожидался GeoJSON-объект в {path}")

    if payload.get("type") == "FeatureCollection":
        features = list(payload.get("features") or [])
    elif payload.get("type") == "Feature":
        features = [payload]
    else:
        raise ReferenceDataError(f"ожидался FeatureCollection/Feature в {path}")

    result: dict[str, dict] = {}
    for feature in features:
        if not isinstance(feature, dict):
            continue
        properties = feature.get("properties") or {}
        aoi_id = _clean(properties.get("aoi_id") or feature.get("id"))
        geometry = feature.get("geometry")
        if aoi_id and isinstance(geometry, dict):
            result[str(aoi_id)] = geometry
    return result


def _load_aoi_dataset(data_dir: Path) -> tuple[list[dict], int]:
    """Строки участков с геометрией и число найденных геометрий."""
    path = data_dir / REFERENCE_FILES["aoi"]
    rows = _read_csv_rows(path)
    geometries = _load_geometry_by_aoi(data_dir / REFERENCE_FILES["geometry"])

    result: list[dict] = []
    for raw in rows:
        aoi_id = _clean(raw.get("aoi_id"))
        if not aoi_id:
            continue
        result.append(
            {
                "aoi_id": str(aoi_id),
                "name": _clean(raw.get("name")),
                "region": _clean(raw.get("region")),
                "analysis_start_year": _to_int(raw.get("analysis_start_year")),
                "analysis_end_year": _to_int(raw.get("analysis_end_year")),
                "area_ha": _to_float(raw.get("area_ha")),
                "selection_role": _clean(raw.get("selection_role")),
                "project_status": _clean(raw.get("project_status")),
                "stand_age": _to_float(raw.get("stand_age")),
                "dominant_species": _clean(raw.get("dominant_species")),
                "site_class": _clean(raw.get("site_class")),
                "bbox_west": _to_float(raw.get("bbox_west")),
                "bbox_south": _to_float(raw.get("bbox_south")),
                "bbox_east": _to_float(raw.get("bbox_east")),
                "bbox_north": _to_float(raw.get("bbox_north")),
                "baseline_id": _clean(raw.get("baseline_id")),
                "geometry_geojson": geometries.get(str(aoi_id)),
            }
        )
    return result, len(geometries)


def _load_sources_dataset(data_dir: Path) -> list[dict]:
    """Строки источников из ``sources.csv``."""
    rows = _read_csv_rows(data_dir / REFERENCE_FILES["sources"])
    result: list[dict] = []
    for raw in rows:
        source_id = _clean(raw.get("source_id"))
        if not source_id:
            continue
        row = {"source_id": str(source_id)}
        row.update({column: _clean(raw.get(column)) for column in _SOURCE_COLUMNS})
        result.append(row)
    return result


def _load_parameters_dataset(data_dir: Path) -> list[dict]:
    """Строки параметров методики из ``parameters.csv``."""
    rows = _read_csv_rows(data_dir / REFERENCE_FILES["parameters"])
    result: list[dict] = []
    for raw in rows:
        parameter = _clean(raw.get("parameter"))
        if not parameter:
            continue
        row = {"parameter": str(parameter)}
        row.update({column: _clean(raw.get(column)) for column in _PARAMETER_COLUMNS})
        result.append(row)
    return result


def _load_baseline_dataset(data_dir: Path) -> list[dict]:
    """Строки базовой линии (референсные годы раскладываются по колонкам)."""
    rows = _read_csv_rows(data_dir / REFERENCE_FILES["baseline"])
    return [_normalize_baseline_row(raw) for raw in rows]


def _load_catalog_dataset(data_dir: Path) -> list[dict]:
    """Строки каталога файлов с JSON-полями в виде текста."""
    rows = _read_csv_rows(data_dir / REFERENCE_FILES["catalog"])
    return [
        _normalize_catalog_row(raw)
        for raw in rows
        if _clean(raw.get("relative_path")) is not None
    ]


def _build_datasets(data_dir: Path) -> tuple[dict[str, list[dict]], dict[str, dict]]:
    """Читает все справочники и метаданные файлов (SHA-256, размер, строки)."""
    missing = [
        relative
        for relative in REFERENCE_FILES.values()
        if not (data_dir / relative).is_file()
    ]
    if missing:
        raise ReferenceDataError(
            f"не найдены файлы справочников в {data_dir}: " + ", ".join(missing)
        )

    aoi_rows, geometry_count = _load_aoi_dataset(data_dir)
    datasets: dict[str, list[dict]] = {
        "aoi": aoi_rows,
        "sources": _load_sources_dataset(data_dir),
        "parameters": _load_parameters_dataset(data_dir),
        "baseline": _load_baseline_dataset(data_dir),
        "catalog": _load_catalog_dataset(data_dir),
    }

    file_meta: dict[str, dict] = {}
    for kind, relative in REFERENCE_FILES.items():
        path = data_dir / relative
        row_count = geometry_count if kind == "geometry" else len(datasets[kind])
        file_meta[kind] = {
            "relative_path": relative.replace("\\", "/"),
            "sha256": _file_sha256(path),
            "size_bytes": path.stat().st_size,
            "row_count": row_count,
        }
    return datasets, file_meta


# --------------------------- полнота и журнал ---------------------------

def _reference_counts(session: Session) -> dict[str, int]:
    """Число строк по таблицам справочников (включая AOI с геометрией)."""
    return {
        "aoi": session.scalar(select(func.count()).select_from(models.Aoi)) or 0,
        "aoi_with_geometry": session.scalar(
            select(func.count())
            .select_from(models.Aoi)
            .where(
                models.Aoi.geometry_geojson.is_not(None),
                models.Aoi.geometry_geojson != "",
            )
        )
        or 0,
        "sources": session.scalar(select(func.count()).select_from(models.Source)) or 0,
        "parameters": session.scalar(
            select(func.count()).select_from(models.Parameter)
        )
        or 0,
        "baseline": session.scalar(select(func.count()).select_from(models.Baseline)) or 0,
        "catalog": session.scalar(select(func.count()).select_from(models.Catalog)) or 0,
        "reference_import": session.scalar(
            select(func.count()).select_from(models.ReferenceImport)
        )
        or 0,
    }


def _counts_complete(counts: dict[str, int]) -> bool:
    """Полнота справочников: AOI с геометрией, sources, провенанс и методика.

    ``catalog`` входит в критерий: пустой каталог файлов означает, что
    справочники не импортированы (или импортированы частично), и авто-сидинг
    должен сработать. ``sources`` проверяется там же — на них ссылаются
    параметры и каталог.
    """
    return (
        counts["aoi"] > 0
        and counts["aoi_with_geometry"] > 0
        and counts["sources"] > 0
        and counts["baseline"] > 0
        and counts["parameters"] > 0
        and counts["catalog"] > 0
    )


def is_reference_complete(session: Session | None = None) -> bool:
    """Загружены ли справочники в БД (AOI с геометрией, sources, baseline,
    parameters, catalog)."""
    with _session_scope(session, write=False) as (sess, _owned):
        return _counts_complete(_reference_counts(sess))


def reference_generation(session: Session | None = None) -> Any:
    """Метка версии справочников: последний ``imported_at`` журнала импорта.

    Меняется при каждом импорте, поэтому кэш ``ReferenceData`` не отдаёт
    устаревшие данные после обновления справочников.
    """
    with _session_scope(session, write=False) as (sess, _owned):
        return sess.scalar(select(func.max(models.ReferenceImport.imported_at)))


def _ledger_is_fresh(session: Session, file_meta: dict[str, dict]) -> bool:
    """Совпадает ли журнал импорта с текущими файлами (путь, SHA-256, размер)."""
    ledger = {
        row.relative_path: row
        for row in session.scalars(select(models.ReferenceImport)).all()
    }
    for meta in file_meta.values():
        row = ledger.get(meta["relative_path"])
        if (
            row is None
            or row.sha256 != meta["sha256"]
            or row.size_bytes != meta["size_bytes"]
        ):
            return False
    return True


def _write_ledger(session: Session, file_meta: dict[str, dict]) -> None:
    """Пишет строки журнала импорта (по одной на файл справочника)."""
    imported_at = models.utcnow()
    rows = [
        {
            "relative_path": meta["relative_path"],
            "kind": kind,
            "sha256": meta["sha256"],
            "size_bytes": meta["size_bytes"],
            "row_count": meta["row_count"],
            "imported_at": imported_at,
        }
        for kind, meta in file_meta.items()
    ]
    _upsert(models.ReferenceImport, rows, ["relative_path"], {}, session)


def _prune_table(
    session: Session, model: type, key_fields: tuple[str, ...], valid_keys: set
) -> int:
    """Удаляет строки модели, ключа которых нет в наборе ``valid_keys``."""
    deleted = 0
    for row in session.scalars(select(model)).all():
        values = tuple(getattr(row, field) for field in key_fields)
        key = values[0] if len(values) == 1 else values
        if key not in valid_keys:
            session.delete(row)
            deleted += 1
    if deleted:
        session.flush()
    return deleted


def _prune_reference(
    session: Session, datasets: dict[str, list[dict]], file_meta: dict[str, dict]
) -> dict[str, int]:
    """Удаляет строки, отсутствующие в CSV (сначала дочерние таблицы)."""
    # ``data_fragment.source_id`` — FK на ``sources``: сначала убираем
    # провенанс скачанных фрагментов для источников, которых больше нет,
    # иначе удаление ``sources`` упадёт на внешнем ключе.
    valid_sources = {row["source_id"] for row in datasets["sources"]}
    session.execute(
        delete(models.DataFragment).where(
            models.DataFragment.source_id.notin_(valid_sources)
        )
    )
    plan = (
        (
            models.Catalog,
            ("relative_path",),
            {row["relative_path"] for row in datasets["catalog"]},
        ),
        (
            models.Baseline,
            ("aoi_id", "pool", "year_start"),
            {
                (row["aoi_id"], row["pool"], row["year_start"])
                for row in datasets["baseline"]
            },
        ),
        (
            models.Parameter,
            ("parameter",),
            {row["parameter"] for row in datasets["parameters"]},
        ),
        (models.Aoi, ("aoi_id",), {row["aoi_id"] for row in datasets["aoi"]}),
        (models.Source, ("source_id",), {row["source_id"] for row in datasets["sources"]}),
        (
            models.ReferenceImport,
            ("relative_path",),
            {meta["relative_path"] for meta in file_meta.values()},
        ),
    )
    return {
        model.__tablename__: _prune_table(session, model, fields, keys)
        for model, fields, keys in plan
    }


def _import_datasets(
    session: Session, datasets: dict[str, list[dict]]
) -> dict[str, int]:
    """Импорт в порядке зависимостей: sources -> aoi -> parameters -> ..."""
    return {
        "sources": upsert_sources(datasets["sources"], session=session),
        "aoi": upsert_aoi(datasets["aoi"], session=session),
        "parameters": upsert_parameters(datasets["parameters"], session=session),
        "baseline": upsert_baseline(datasets["baseline"], session=session),
        "catalog": upsert_catalog(datasets["catalog"], session=session),
    }


def _reference_result(
    data_dir: Path,
    *,
    checked: bool,
    seeded: bool,
    complete: bool,
    fresh: bool,
    counts: dict[str, int],
    imported: dict[str, int] | None = None,
    pruned: dict[str, int] | None = None,
    file_rows: dict[str, int] | None = None,
) -> dict:
    """Единая форма результата ``ensure_reference_data``/``--check``."""
    return {
        "data_dir": str(data_dir),
        "checked": checked,
        "seeded": seeded,
        "complete": complete,
        "fresh": fresh,
        "counts": counts,
        "imported": imported or {},
        "pruned": pruned or {},
        "file_rows": file_rows or {},
    }


def ensure_reference_data(
    data_dir: str | Path | None = None,
    session: Session | None = None,
    force: bool = False,
    prune: bool = False,
    check: bool = False,
) -> dict:
    """Загружает справочники из ``app/data`` в БД (идемпотентно).

    Порядок импорта: sources -> aoi -> parameters -> baseline -> catalog ->
    reference_import. Повторный импорт не плодит строк (upsert по ключам) и
    обновляет журнал ``reference_import``.

    Режимы:
    - ``check=True`` — только чтение: ничего не пишет, возвращает полноту;
    - ``force=True`` — полный повторный импорт даже при свежем журнале;
    - ``prune=True`` — удаляет строки, которых нет в CSV.

    При ошибке транзакция откатывается, поднимается :class:`ReferenceDataError`.
    """
    root = Path(data_dir) if data_dir is not None else DEFAULT_DATA_DIR
    datasets, file_meta = _build_datasets(root)
    file_rows = {kind: meta["row_count"] for kind, meta in file_meta.items()}

    if check:
        try:
            with _session_scope(session, write=False) as (sess, _owned):
                counts = _reference_counts(sess)
                complete = _counts_complete(counts)
                fresh = _ledger_is_fresh(sess, file_meta)
        except ReferenceDataError:
            raise
        except Exception as exc:
            raise ReferenceDataError(
                f"не удалось прочитать справочники из БД: {exc}"
            ) from exc
        return _reference_result(
            root,
            checked=True,
            seeded=False,
            complete=complete,
            fresh=fresh,
            counts=counts,
            file_rows=file_rows,
        )

    sess: Session | None = None
    try:
        with _session_scope(session) as (sess, _owned):
            counts = _reference_counts(sess)
            complete = _counts_complete(counts)
            fresh = _ledger_is_fresh(sess, file_meta)

            # Быстрый путь: справочники полны и файлы не менялись — только
            # освежаем журнал импорта, не переписывая сами данные.
            if not force and complete and fresh:
                _write_ledger(sess, file_meta)
                counts = _reference_counts(sess)
                return _reference_result(
                    root,
                    checked=False,
                    seeded=False,
                    complete=complete,
                    fresh=True,
                    counts=counts,
                    file_rows=file_rows,
                )

            imported = _import_datasets(sess, datasets)
            pruned = (
                _prune_reference(sess, datasets, file_meta) if prune else {}
            )
            _write_ledger(sess, file_meta)
            counts = _reference_counts(sess)
            return _reference_result(
                root,
                checked=False,
                seeded=True,
                complete=_counts_complete(counts),
                fresh=True,
                counts=counts,
                imported=imported,
                pruned=pruned,
                file_rows=file_rows,
            )
    except ReferenceDataError:
        if sess is not None:
            sess.rollback()
        raise
    except Exception as exc:
        if sess is not None:
            sess.rollback()
        raise ReferenceDataError(
            f"не удалось загрузить справочники из {root}: {exc}"
        ) from exc


# ------------------------------ задания (E4) ------------------------------

# Допустимые статусы асинхронного задания.
JOB_STATUSES = frozenset({"queued", "running", "ok", "failed"})


def _job_row_to_dict(row: models.Job, *, include_request: bool = True) -> dict:
    """ORM-строка задания -> словарь для API."""
    result = {
        "job_id": row.job_id,
        "status": row.status,
        "session_hash": row.session_hash,
        "calc_id": row.calc_id,
        "error": row.error,
        "created_at": row.created_at,
        "started_at": row.started_at,
        "finished_at": row.finished_at,
    }
    if include_request:
        result["request_json"] = row.request_json
    return result


def create_job(
    request: Mapping[str, Any] | str,
    session: Session | None = None,
    session_hash: str | None = None,
) -> dict:
    """Создаёт задание в статусе ``queued`` и возвращает его описание."""
    request_json = request if isinstance(request, str) else _json_dumps(request)
    row = models.Job(
        job_id=str(uuid4()),
        status="queued",
        session_hash=session_hash,
        request_json=request_json,
    )
    with _session_scope(session) as (sess, owned):
        sess.add(row)
        # Внешняя сессия: flush, чтобы строка была видна до её commit.
        if not owned:
            sess.flush()
        return _job_row_to_dict(row)


def get_job(
    job_id: str,
    session: Session | None = None,
    session_hash: str | None = None,
) -> dict | None:
    """Читает задание по ``job_id`` (или ``None``)."""
    with _session_scope(session, write=False) as (sess, _owned):
        row = sess.get(models.Job, str(job_id))
        if row is None:
            return None
        if session_hash is not None and row.session_hash != session_hash:
            return None
        return _job_row_to_dict(row)


def list_jobs(
    limit: int = 50,
    offset: int = 0,
    session: Session | None = None,
    session_hash: str | None = None,
) -> tuple[list[dict], int]:
    """Страница заданий (новые сверху) и общее число записей."""
    if limit <= 0:
        raise ValueError("limit должен быть положительным")
    if offset < 0:
        raise ValueError("offset не может быть отрицательным")
    with _session_scope(session, write=False) as (sess, _owned):
        stmt = (
            select(models.Job)
            .options(defer(models.Job.request_json))
            .order_by(models.Job.created_at.desc(), models.Job.job_id.desc())
            .limit(limit)
            .offset(offset)
        )
        count_stmt = select(func.count()).select_from(models.Job)
        owner_filter = _session_filter(models.Job.session_hash, session_hash)
        if owner_filter is not None:
            stmt = stmt.where(owner_filter)
            count_stmt = count_stmt.where(owner_filter)
        rows = list(sess.scalars(stmt).all())
        total = sess.scalar(count_stmt) or 0
        return [
            _job_row_to_dict(row, include_request=False) for row in rows
        ], int(total)


def count_pending_jobs(
    session: Session | None = None,
    session_hash: str | None = None,
) -> int:
    """Число активных заданий (``queued``/``running``), опционально по сессии."""
    stmt = (
        select(func.count())
        .select_from(models.Job)
        .where(models.Job.status.in_(("queued", "running")))
    )
    owner_filter = _session_filter(models.Job.session_hash, session_hash)
    if owner_filter is not None:
        stmt = stmt.where(owner_filter)
    with _session_scope(session, write=False) as (sess, _owned):
        return int(sess.scalar(stmt) or 0)


def claim_next_job(session: Session | None = None) -> dict | None:
    """Атомарно переводит старейшее ``queued``-задание в ``running``.

    Выборка и обновление разделены проверкой ``status='queued'`` в ``UPDATE``:
    если задание успели забрать, ``rowcount`` равен нулю и цикл пробует
    следующее. Возвращает описание задания или ``None``, если очередь пуста.
    """
    with _session_scope(session) as (sess, _owned):
        while True:
            job_id = sess.scalar(
                select(models.Job.job_id)
                .where(models.Job.status == "queued")
                .order_by(models.Job.created_at, models.Job.job_id)
                .limit(1)
            )
            if job_id is None:
                return None
            result = sess.execute(
                update(models.Job)
                .where(
                    models.Job.job_id == job_id,
                    models.Job.status == "queued",
                )
                .values(status="running", started_at=models.utcnow())
            )
            if result.rowcount:
                row = sess.get(models.Job, job_id)
                return None if row is None else _job_row_to_dict(row)


def finish_job(
    job_id: str,
    calc_id: str | None = None,
    error: str | None = None,
    session: Session | None = None,
) -> dict | None:
    """Завершает ``running``-задание: ``ok`` при отсутствии ошибки, иначе ``failed``.

    Терминальный переход условный (``WHERE status='running'``): если задание
    уже завершило другое владельческое окончание (например, остановка
    сервиса), возвращается ``None`` и статус не переворачивается.
    """
    values: dict[str, Any] = {
        "status": "failed" if error is not None else "ok",
        "finished_at": models.utcnow(),
        "calc_id": calc_id,
        "error": error,
    }
    with _session_scope(session) as (sess, owned):
        result = sess.execute(
            update(models.Job)
            .where(
                models.Job.job_id == str(job_id),
                models.Job.status == "running",
            )
            .values(**values)
        )
        if not result.rowcount:
            return None
        row = sess.get(models.Job, str(job_id))
        if row is None:
            return None
        if not owned:
            sess.flush()
        return _job_row_to_dict(row)


def requeue_running(session: Session | None = None) -> int:
    """Возвращает зависшие ``running`` в ``queued`` (перезапуск процесса)."""
    with _session_scope(session) as (sess, _owned):
        result = sess.execute(
            update(models.Job)
            .where(models.Job.status == "running")
            .values(status="queued", started_at=None)
        )
        return result.rowcount or 0


def prune_history(days: int, session: Session | None = None) -> dict:
    """Удаляет старые задания, расчёты и провенанс фрагментов (retention).

    Задания ``queued``/``running`` не трогаются: активную работу нельзя
    потерять. Дочерние ``calc_*`` удаляются каскадом (``ON DELETE CASCADE``).
    Строки ``data_fragment`` старше ``days`` удаляются вместе с историей,
    чтобы провенанс не ссылался на давно удалённые файлы кэша.
    Все удаления выполняются в одной транзакции; возвращаются счётчики.
    """
    if days <= 0:
        raise ValueError("days должен быть положительным")
    cutoff = models.utcnow() - timedelta(days=days)
    with _session_scope(session) as (sess, _owned):
        jobs = sess.execute(
            delete(models.Job).where(
                models.Job.status.in_(("ok", "failed")),
                models.Job.created_at < cutoff,
            )
        ).rowcount or 0
        calcs = sess.execute(
            delete(models.Calc).where(models.Calc.created_at < cutoff)
        ).rowcount or 0
        fragments = sess.execute(
            delete(models.DataFragment).where(
                models.DataFragment.created_at < cutoff
            )
        ).rowcount or 0
        return {
            "jobs": int(jobs),
            "calcs": int(calcs),
            "fragments": int(fragments),
        }


__all__ = [
    "ALLOWED_STATUSES",
    "JOB_STATUSES",
    "CalcConflict",
    "DEFAULT_DATA_DIR",
    "REFERENCE_FILES",
    "ReferenceDataError",
    "claim_next_job",
    "compute_input_hash",
    "count_pending_jobs",
    "create_job",
    "delete_data_fragments",
    "ensure_reference_data",
    "find_by_input_hash",
    "finish_job",
    "get_calc",
    "get_data_fragment",
    "get_job",
    "is_reference_complete",
    "list_calcs",
    "list_data_fragments",
    "list_jobs",
    "load_aois",
    "load_baseline",
    "load_catalog_records",
    "load_parameters",
    "load_sources",
    "prune_history",
    "reference_generation",
    "requeue_running",
    "save_calc",
    "source_exists",
    "upsert_aoi",
    "upsert_baseline",
    "upsert_catalog",
    "upsert_data_fragment",
    "upsert_parameters",
    "upsert_reference_import",
    "upsert_sources",
]

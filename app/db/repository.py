"""Репозиторий слоя персистентности (срез S9).

Функции принимают необязательную ``session``. Если сессия передана (тесты,
сервисный слой), её жизненным циклом управляет вызывающий код; если нет —
функция открывает сессию от движка по умолчанию. Записывающие операции
коммитят собственную сессию, read-only операции — нет.

JSON-поля (``hist_means``, ``source_ids``, ``urls``, ``report_json``) хранятся
в БД как ``TEXT`` и конвертируются на границе репозитория.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from contextlib import contextmanager
from typing import Any, Iterator
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.db import models
from app.db.session import get_default_session_factory

# Допустимые статусы расчёта. ``None`` нормализуется в ``failed``.
ALLOWED_STATUSES = frozenset({"ok", "partial", "failed"})

# Статусы, которыми можно перекрыть ранее сохранённый ``failed``.
_SUCCESS_STATUSES = frozenset({"ok", "partial"})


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

def _json_dumps(value: Any) -> str:
    """Канонический JSON (UTF-8, без лишних пробелов) в строку."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _json_loads(value: str | None, default: Any = None) -> Any:
    """JSON из TEXT; ``None``/пустая строка дают ``default``."""
    if value is None or value == "":
        return default
    return json.loads(value)


def _canonical_json(value: Any) -> str:
    """Стабильная строка для хеширования (порядок ключей не важен)."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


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


def compute_input_hash(report: dict, fingerprint: Any = None) -> str:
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
    report_json: str,
) -> str:
    """Политика для найденной записи: ``failed`` перекрывается успехом.

    Возвращает ``calc_id`` существующей записи (идемпотентность).
    """
    if existing.status == "failed" and status in _SUCCESS_STATUSES:
        existing.status = status
        existing.status_reason = report.get("status_reason")
        existing.report_json = report_json
    return existing.calc_id


def save_calc(
    report: dict,
    session: Session | None = None,
    fingerprint: Any = None,
) -> str:
    """Сохраняет отчёт расчёта и возвращает ``calc_id``.

    Политика:
    - запись с тем же ``input_hash`` уже есть — новая не создаётся; если
      сохранённый статус ``failed``, а новый — ``ok``/``partial``, запись
      обновляется (report/status/status_reason), ``calc_id`` сохраняется;
    - в остальных случаях возвращается ``calc_id`` существующей записи;
    - гонка вставок разрешается ``ON CONFLICT DO NOTHING`` + повторным чтением.
    """
    status = _normalize_status(report)
    input_hash = compute_input_hash(report, fingerprint=fingerprint)
    report_json = _json_dumps(report)

    with _session_scope(session) as (sess, _owned):
        existing = sess.scalar(
            select(models.CalcResult).where(models.CalcResult.input_hash == input_hash)
        )
        if existing is not None:
            calc_id = _apply_existing(existing, status, report, report_json)
            sess.flush()
            return calc_id

        calc_id = _as_calc_id(report.get("calc_id"))
        stmt = (
            sqlite_insert(models.CalcResult)
            .values(
                calc_id=calc_id,
                status=status,
                status_reason=report.get("status_reason"),
                input_hash=input_hash,
                report_json=report_json,
            )
            .on_conflict_do_nothing(index_elements=["input_hash"])
        )
        sess.execute(stmt)
        sess.flush()
        # Гонка: параллельный процесс мог вставить запись с тем же хешем.
        winner = sess.scalar(
            select(models.CalcResult).where(models.CalcResult.input_hash == input_hash)
        )
        if winner is not None:
            winner_id = _apply_existing(winner, status, report, report_json)
            sess.flush()
            return winner_id
        return calc_id


def get_calc(calc_id: str, session: Session | None = None) -> dict | None:
    """Читает сохранённый расчёт по ``calc_id`` (или ``None``)."""
    with _session_scope(session, write=False) as (sess, _owned):
        row = sess.get(models.CalcResult, str(calc_id))
        return _calc_row_to_dict(row)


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
) -> tuple[list[dict], int]:
    """Страница истории расчётов и общее число записей.

    Новые записи сверху (``created_at DESC``, затем ``calc_id``), чтобы
    порядок был стабильным при одинаковых метках времени. ``status``
    фильтрует по ``ok|partial|failed``; недопустимый статус — ``ValueError``.
    """
    if limit <= 0:
        raise ValueError("limit должен быть положительным")
    if offset < 0:
        raise ValueError("offset не может быть отрицательным")
    if status is not None and status not in ALLOWED_STATUSES:
        raise ValueError(f"недопустимый статус: {status!r}")

    with _session_scope(session, write=False) as (sess, _owned):
        stmt = select(models.CalcResult)
        count_stmt = select(func.count()).select_from(models.CalcResult)
        if status is not None:
            stmt = stmt.where(models.CalcResult.status == status)
            count_stmt = count_stmt.where(models.CalcResult.status == status)
        stmt = (
            stmt.order_by(
                models.CalcResult.created_at.desc(),
                models.CalcResult.calc_id.desc(),
            )
            .limit(limit)
            .offset(offset)
        )
        rows = sess.scalars(stmt).all()
        total = sess.scalar(count_stmt) or 0

    items = [_calc_row_to_dict(row) for row in rows]
    return [item for item in items if item is not None], int(total)


def _calc_row_to_dict(row: models.CalcResult | None) -> dict | None:
    """ORM-строка расчёта -> словарь для сервисного слоя."""
    if row is None:
        return None
    return {
        "calc_id": row.calc_id,
        "status": row.status,
        "status_reason": row.status_reason,
        "input_hash": row.input_hash,
        "report": _json_loads(row.report_json, default={}),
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


def load_baseline(
    session: Session | None = None,
    aoi_id: str | None = None,
    pool: str | None = None,
) -> list[dict]:
    """Строки базовой линии из БД (с фильтрами по участку и пулу).

    ``hist_means`` возвращается развёрнутым словарём «год -> значение».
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
        "hist_means": _json_loads(row.hist_means_json, default={}),
        "kind": row.kind,
        "source_start": row.source_start,
        "source_end": row.source_end,
    }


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
    сериализуется как JSON (например, ``hist_means`` -> ``hist_means_json``).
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
                _json_dumps(value) if key in json_fields and value is not None else value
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
    """Upsert участков по ``aoi_id``."""
    return _upsert(models.Aoi, rows, ["aoi_id"], {}, session)


def upsert_sources(rows: Iterable[dict], session: Session | None = None) -> int:
    """Upsert источников по ``source_id`` (``urls`` — список URL)."""
    return _upsert(models.Source, rows, ["source_id"], {"urls": "urls"}, session)


def upsert_parameters(rows: Iterable[dict], session: Session | None = None) -> int:
    """Upsert параметров по имени ``parameter``."""
    return _upsert(models.Parameter, rows, ["parameter"], {}, session)


def upsert_baseline(rows: Iterable[dict], session: Session | None = None) -> int:
    """Upsert базовой линии по ``(aoi_id, pool, year_start)``.

    Ключ ``hist_means`` (словарь «год -> значение») сериализуется в JSON.
    """
    return _upsert(
        models.Baseline,
        rows,
        ["aoi_id", "pool", "year_start"],
        {"hist_means": "hist_means_json"},
        session,
    )


def upsert_catalog(rows: Iterable[dict], session: Session | None = None) -> int:
    """Upsert каталога по ``relative_path`` (``source_ids`` — список строк)."""
    return _upsert(
        models.Catalog, rows, ["relative_path"], {"source_ids": "source_ids"}, session
    )


__all__ = [
    "ALLOWED_STATUSES",
    "compute_input_hash",
    "find_by_input_hash",
    "get_calc",
    "load_baseline",
    "load_parameters",
    "save_calc",
    "upsert_aoi",
    "upsert_baseline",
    "upsert_catalog",
    "upsert_parameters",
    "upsert_sources",
]

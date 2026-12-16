"""Тесты нормализации отчёта в таблицы ``calc_*`` и обратной сборки.

Проверяют roundtrip отчёта контракта 1.2, сохранение порядка массивов,
толерантность к неполным отчётам, идемпотентность записи, политику
``failed -> ok``, неизменность снапшота ``report_json`` и fallback на него,
а также отсутствие N+1 в истории расчётов.

Все тесты работают с in-memory SQLite: боевая БД не создаётся.
"""

from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, update
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import models, normalize, repository
from app.db.base import Base
from app.db.session import reset_default_engine

REPO_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_REPORT = Path(__file__).resolve().parent / "fixtures" / "sample_report.json"

# Боевые файлы БД: тесты не должны их создавать.
PROD_DB_PATHS = (REPO_ROOT / "var" / "app.db", REPO_ROOT / "app" / "data" / "app.db")


@pytest.fixture(autouse=True)
def _isolate_default_engine(monkeypatch):
    """Guard: тесты не создают и не трогают боевую БД."""
    existed = {path: path.exists() for path in PROD_DB_PATHS}
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    reset_default_engine()
    try:
        yield
    finally:
        reset_default_engine()
        assert {path: path.exists() for path in PROD_DB_PATHS} == existed


@pytest.fixture()
def engine():
    """In-memory SQLite с общей базой в пределах процесса (StaticPool)."""
    eng = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(eng)
    try:
        yield eng
    finally:
        eng.dispose()


@pytest.fixture()
def session_factory(engine):
    """Фабрика сессий поверх тестового движка."""
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture()
def session(session_factory):
    """Сессия поверх тестового движка."""
    with session_factory() as sess:
        yield sess


@pytest.fixture()
def sample_report() -> dict:
    """Полный образец отчёта контракта 1.2 из фикстур."""
    return json.loads(SAMPLE_REPORT.read_text(encoding="utf-8"))


def _json_normalize(value):
    """Приводит значение к JSON-представлению (сравнение без учёта порядка)."""
    return json.loads(json.dumps(value, ensure_ascii=False, sort_keys=True))


def _minimal_report() -> dict:
    """Неполный отчёт: ``failed``, пустые массивы и ``null`` в опциональных блоках."""
    return {
        "status": "failed",
        "status_reason": "нет данных",
        "input": {
            "aoi_ids": ["RU_TVER_01"],
            "area_ha": 10.0,
            "year_start": 2019,
            "year_end": 2020,
            "geometry": None,
        },
        "stock": None,
        "units": None,
        "uncertainty": None,
        "yearly": {
            "points": [],
            "cumulative_delta_tc_ha": 0.0,
            "cumulative_emissions_t_co2e": 0.0,
        },
        "changes_geojson": {"type": "FeatureCollection", "features": []},
        "sources": [],
        "warnings": [],
        "params": {"cf_agb": 0.5},
        "schema_version": "1.2",
        "dates": None,
        "methodology": None,
    }


# ------------------------------ roundtrip ------------------------------


def test_roundtrip_sample_report(session, sample_report):
    """Отчёт сохраняется и собирается обратно из нормализованных таблиц."""
    calc_id = repository.save_calc(sample_report, session=session)
    session.commit()

    assert normalize.is_complete_rows(session, calc_id)

    stored = repository.get_calc(calc_id, session=session)
    assert stored is not None
    assert _json_normalize(stored["report"]) == _json_normalize(sample_report)

    direct = normalize.read_report_dict(session, calc_id)
    assert _json_normalize(direct) == _json_normalize(sample_report)


def test_roundtrip_minimal_report(session):
    """Неполный отчёт (failed, пустые массивы, null) читается без искажений."""
    report = _minimal_report()
    calc_id = repository.save_calc(report, session=session)
    session.commit()

    assert normalize.is_complete_rows(session, calc_id)

    stored = repository.get_calc(calc_id, session=session)
    assert stored is not None
    expected = {**report, "calc_id": calc_id}
    assert _json_normalize(stored["report"]) == _json_normalize(expected)
    assert stored["status"] == "failed"


# ------------------------------ порядок ------------------------------


def test_array_order_is_preserved(session, sample_report):
    """Порядок sources/changes/warnings/input.aoi_ids/by_aoi сохраняется."""
    report = copy.deepcopy(sample_report)
    report["input"]["aoi_ids"] = [
        "RU_TVER_01",
        "RU_VOLOGDA_02",
        "RU_MORDOVIA_03",
    ]
    report["stock"]["by_aoi"] = [
        {
            "aoi_id": aoi_id,
            "current_tc_ha": 80.0 + index,
            "area_ha": 1000.0 + index,
            "total_tc": 80000.0 + index,
        }
        for index, aoi_id in enumerate(report["input"]["aoi_ids"])
    ]
    report["warnings"] = ["третье", "первое", "второе"]
    feature = report["changes_geojson"]["features"][0]
    report["changes_geojson"]["features"] = [
        copy.deepcopy(feature) for _ in range(3)
    ]
    for index, item in enumerate(report["changes_geojson"]["features"]):
        item["properties"]["delta_c_tc"] = -100.0 - index

    calc_id = repository.save_calc(report, session=session)
    session.commit()

    stored = repository.get_calc(calc_id, session=session)["report"]
    assert stored["sources"] == report["sources"]
    assert stored["warnings"] == report["warnings"]
    assert stored["input"]["aoi_ids"] == report["input"]["aoi_ids"]
    assert [item["aoi_id"] for item in stored["stock"]["by_aoi"]] == [
        item["aoi_id"] for item in report["stock"]["by_aoi"]
    ]
    assert [item["properties"]["delta_c_tc"] for item in
            stored["changes_geojson"]["features"]] == [
        item["properties"]["delta_c_tc"]
        for item in report["changes_geojson"]["features"]
    ]


# --------------------------- идемпотентность ---------------------------


def test_repeat_with_same_hash_does_not_duplicate_rows(session, sample_report):
    """Повторное сохранение того же входа не плодит ни шапку, ни детей."""
    first = repository.save_calc(sample_report, session=session)
    session.commit()

    changed = copy.deepcopy(sample_report)
    changed["calc_id"] = "00000000-0000-4000-8000-0000000000ee"
    changed["warnings"] = ["предупреждение из повтора"]
    second = repository.save_calc(changed, session=session)
    session.commit()

    assert second == first
    assert session.query(models.Calc).count() == 1
    assert session.query(models.CalcWarning).count() == 0
    assert session.query(models.CalcSource).count() == len(sample_report["sources"])

    stored = repository.get_calc(first, session=session)
    # Снапшот не переписывается при повторе с тем же статусом.
    assert stored["report"]["warnings"] == sample_report["warnings"]


def test_failed_then_ok_replaces_child_rows(session, sample_report):
    """``failed -> ok`` перезаписывает шапку и заменяет все дочерние строки."""
    failed = copy.deepcopy(sample_report)
    failed["status"] = "failed"
    failed["status_reason"] = "нет данных"
    failed["warnings"] = ["старое предупреждение"]
    failed["yearly"] = {
        "points": [],
        "cumulative_delta_tc_ha": 0.0,
        "cumulative_emissions_t_co2e": 0.0,
    }
    failed["stock"] = None

    calc_id = repository.save_calc(failed, session=session)
    session.commit()
    assert session.query(models.CalcWarning).one().text == "старое предупреждение"
    assert session.query(models.CalcYearly).count() == 0

    ok = copy.deepcopy(sample_report)
    ok["status"] = "ok"
    ok["status_reason"] = None
    ok["warnings"] = ["новое предупреждение"]
    assert repository.save_calc(ok, session=session) == calc_id
    session.commit()
    session.expire_all()

    stored = repository.get_calc(calc_id, session=session)
    assert stored["status"] == "ok"
    assert stored["status_reason"] is None

    # Старых дочерних строк нет: предупреждение заменено, yearly восстановлен.
    warnings = session.query(models.CalcWarning).all()
    assert [row.text for row in warnings] == ["новое предупреждение"]
    assert session.query(models.CalcYearly).count() == len(ok["yearly"]["points"])
    assert session.query(models.CalcStock).count() == 1
    assert _json_normalize(stored["report"]) == _json_normalize(ok)


def test_report_json_stays_snapshot(session, sample_report):
    """``report_json`` — неизменный снапшот при повторной записи того же входа."""
    calc_id = repository.save_calc(sample_report, session=session)
    session.commit()

    row = session.get(models.Calc, calc_id)
    first_snapshot = row.report_json
    assert first_snapshot == json.dumps(
        sample_report, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )

    changed = copy.deepcopy(sample_report)
    changed["warnings"] = ["не должно попасть в снапшот"]
    repository.save_calc(changed, session=session)
    session.commit()
    session.expire_all()

    assert session.get(models.Calc, calc_id).report_json == first_snapshot
    assert session.query(models.CalcWarning).count() == 0


# ------------------------------ fallback ------------------------------


def test_get_calc_falls_back_to_snapshot_when_not_normalized(session, sample_report):
    """Без ``normalized_at`` отчёт читается из снапшота ``report_json``."""
    calc_id = repository.save_calc(sample_report, session=session)
    session.commit()

    session.execute(
        update(models.Calc)
        .where(models.Calc.calc_id == calc_id)
        .values(normalized_at=None)
    )
    session.commit()
    session.expire_all()

    assert normalize.read_report_dict(session, calc_id) is None
    assert not normalize.is_complete_rows(session, calc_id)

    stored = repository.get_calc(calc_id, session=session)
    assert _json_normalize(stored["report"]) == _json_normalize(sample_report)


def test_get_calc_falls_back_when_child_rows_missing(session, sample_report):
    """Нехватка дочерних строк — тоже повод взять снапшот."""
    calc_id = repository.save_calc(sample_report, session=session)
    session.commit()

    session.execute(
        models.CalcSource.__table__.delete().where(
            models.CalcSource.calc_id == calc_id
        )
    )
    session.commit()
    session.expire_all()

    assert normalize.read_report_dict(session, calc_id) is None
    assert repository.get_calc(calc_id, session=session)["report"] == sample_report


# ------------------------------ list_calcs ------------------------------


def test_list_calcs_no_n_plus_one_and_ordering(session_factory, engine):
    """История читает детей пачкой (без N+1) и сортирует новые сверху."""
    base = json.loads(SAMPLE_REPORT.read_text(encoding="utf-8"))
    calc_ids: list[str] = []
    with session_factory() as sess:
        for index, status in enumerate(("ok", "partial", "failed")):
            report = copy.deepcopy(base)
            report["status"] = status
            report["status_reason"] = None if status == "ok" else f"причина {index}"
            # Разные годы и calc_id дают разные записи (иначе PK/хеш совпадут).
            report["calc_id"] = f"00000000-0000-4000-8000-00000000000{index}"
            report["input"]["year_end"] = 2022 + index
            calc_ids.append(repository.save_calc(report, session=sess))
        sess.commit()
        start = datetime(2026, 1, 1, 12, 0, 0)
        for index, calc_id in enumerate(calc_ids):
            sess.execute(
                update(models.Calc)
                .where(models.Calc.calc_id == calc_id)
                .values(created_at=start + timedelta(minutes=index))
            )
        sess.commit()

    statements: list[str] = []

    def _collect(_conn, _cursor, statement, _params, _context, _many):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    event.listen(engine, "before_cursor_execute", _collect)
    try:
        with session_factory() as sess:
            items, total = repository.list_calcs(session=sess)
    finally:
        event.remove(engine, "before_cursor_execute", _collect)

    assert total == 3
    assert [item["calc_id"] for item in items] == list(reversed(calc_ids))
    assert len(statements) <= 5  # шапки + count + input_aoi + units
    # Тяжёлый снапшот report_json не читается для списка, если есть дети.
    assert all("report_json" not in statement for statement in statements)
    first = items[0]
    assert first["report"]["input"]["aoi_ids"] == ["RU_TVER_01"]
    assert first["report"]["units"]["potential_units"] == 0
    assert first["report"]["input"]["year_end"] == 2024


def test_list_calcs_filter_by_status(session, sample_report):
    """Фильтр по статусу работает поверх нормализованных строк."""
    for index, status in enumerate(("ok", "failed")):
        report = copy.deepcopy(sample_report)
        report["status"] = status
        report["status_reason"] = None if status == "ok" else "нет данных"
        report["calc_id"] = f"00000000-0000-4000-8000-00000000001{index}"
        report["input"]["year_end"] = 2022 + index
        repository.save_calc(report, session=session)
    session.commit()

    items, total = repository.list_calcs(status="failed", session=session)
    assert total == 1
    assert [item["status"] for item in items] == ["failed"]


# ------------------------------ устойчивость ------------------------------


def test_duplicate_aoi_and_yearly_are_skipped(session, sample_report):
    """Дубли ключей ``by_aoi``/``yearly`` не дают IntegrityError; первое важнее."""
    report = copy.deepcopy(sample_report)
    duplicate_aoi = copy.deepcopy(report["stock"]["by_aoi"][0])
    duplicate_aoi["current_tc_ha"] = 1.0
    report["stock"]["by_aoi"].append(duplicate_aoi)

    duplicate_year = copy.deepcopy(report["yearly"]["points"][0])
    duplicate_year["stock_tc_ha"] = 1.0
    report["yearly"]["points"].append(duplicate_year)

    calc_id = repository.save_calc(report, session=session)
    session.commit()

    assert session.query(models.CalcStockByAoi).count() == 1
    assert session.query(models.CalcYearly).count() == len(
        sample_report["yearly"]["points"]
    )
    assert normalize.is_complete_rows(session, calc_id)

    stored = normalize.read_report_dict(session, calc_id)
    assert [item["aoi_id"] for item in stored["stock"]["by_aoi"]] == [
        sample_report["stock"]["by_aoi"][0]["aoi_id"]
    ]
    assert stored["stock"]["by_aoi"][0]["current_tc_ha"] == pytest.approx(
        sample_report["stock"]["by_aoi"][0]["current_tc_ha"]
    )
    first_point = sample_report["yearly"]["points"][0]
    assert stored["yearly"]["points"][0]["year"] == first_point["year"]
    assert stored["yearly"]["points"][0]["stock_tc_ha"] == pytest.approx(
        first_point["stock_tc_ha"]
    )


def test_get_calc_tolerates_broken_snapshot(session, sample_report):
    """Битый ``report_json`` не даёт 500: отчёт берётся из нормализованных строк."""
    calc_id = repository.save_calc(sample_report, session=session)
    session.commit()

    session.execute(
        update(models.Calc)
        .where(models.Calc.calc_id == calc_id)
        .values(report_json="{это не json")
    )
    session.commit()
    session.expire_all()

    stored = repository.get_calc(calc_id, session=session)
    assert stored is not None
    assert stored["report"]["status"] == sample_report["status"]
    assert stored["report"]["input"]["year_end"] == sample_report["input"]["year_end"]


def test_list_calcs_tolerates_broken_snapshot(session, sample_report):
    """Карточка истории не падает на битом снапшоте при нехватке строк."""
    calc_id = repository.save_calc(sample_report, session=session)
    session.commit()

    # .core-строки удалены, поэтому карточка уйдёт в снапшот — он битый.
    session.execute(
        models.CalcInputAoi.__table__.delete().where(
            models.CalcInputAoi.calc_id == calc_id
        )
    )
    session.execute(
        models.CalcUnits.__table__.delete().where(models.CalcUnits.calc_id == calc_id)
    )
    session.execute(
        update(models.Calc)
        .where(models.Calc.calc_id == calc_id)
        .values(report_json="{это не json")
    )
    session.commit()
    session.expire_all()

    items, total = repository.list_calcs(session=session)
    assert total == 1
    assert items[0]["report"]["input"]["aoi_ids"] == []
    assert items[0]["report"]["units"]["potential_units"] == 0


@pytest.mark.parametrize("snapshot", ["[1]", "42"])
def test_list_calcs_tolerates_non_object_snapshot(session, sample_report, snapshot):
    """Валидный JSON-не-объект в ``report_json`` не роняет карточку истории."""
    calc_id = repository.save_calc(sample_report, session=session)
    session.commit()

    # Дочерних строк нет, поэтому карточка уйдёт в снапшот — он не объект.
    session.execute(
        models.CalcInputAoi.__table__.delete().where(
            models.CalcInputAoi.calc_id == calc_id
        )
    )
    session.execute(
        models.CalcUnits.__table__.delete().where(models.CalcUnits.calc_id == calc_id)
    )
    session.execute(
        update(models.Calc)
        .where(models.Calc.calc_id == calc_id)
        .values(report_json=snapshot)
    )
    session.commit()
    session.expire_all()

    items, total = repository.list_calcs(session=session)

    assert total == 1
    assert items[0]["report"]["input"]["aoi_ids"] == []
    assert items[0]["report"]["units"]["potential_units"] == 0


def test_failed_then_ok_snapshot_uses_existing_calc_id(session, sample_report):
    """``failed -> ok`` пишет в снапшот ``calc_id`` существующей строки."""
    failed = copy.deepcopy(sample_report)
    failed["status"] = "failed"
    failed["status_reason"] = "нет данных"
    failed["calc_id"] = "00000000-0000-4000-8000-0000000000c1"
    calc_id = repository.save_calc(failed, session=session)
    session.commit()
    assert calc_id == failed["calc_id"]

    ok = copy.deepcopy(sample_report)
    ok["status"] = "ok"
    ok["status_reason"] = None
    ok["calc_id"] = "00000000-0000-4000-8000-0000000000c2"
    assert repository.save_calc(ok, session=session) == calc_id
    session.commit()
    session.expire_all()

    snapshot = json.loads(session.get(models.Calc, calc_id).report_json)
    assert snapshot["calc_id"] == calc_id


class _NoopInsertSession:
    """Сессия, где вставка не происходит, а поиск никого не находит."""

    def __init__(self) -> None:
        self.flushed = False

    def scalar(self, *args, **kwargs):
        return None

    def get(self, *args, **kwargs):
        return None

    def flush(self) -> None:
        self.flushed = True

    def execute(self, *args, **kwargs):
        return SimpleNamespace(rowcount=0)


def test_save_calc_raises_when_insert_is_noop():
    """Вставка «в никуда» — конфликт, а не тихий возврат несохранённого id."""
    session = _NoopInsertSession()

    with pytest.raises(repository.CalcConflict):
        repository.save_calc(_minimal_report(), session=session)

    assert session.flushed


def test_save_calc_rejects_foreign_calc_id(session, sample_report):
    """Чужой ``calc_id`` при другом ``input_hash`` — ``CalcConflict``, запись цела."""
    first = repository.save_calc(sample_report, session=session)
    session.commit()

    other = copy.deepcopy(sample_report)
    other["input"]["year_end"] = 2026  # другой вход -> другой input_hash
    with pytest.raises(repository.CalcConflict):
        repository.save_calc(other, session=session)
    session.rollback()

    stored = repository.get_calc(first, session=session)
    assert stored["report"] == sample_report
    assert session.query(models.Calc).count() == 1


def test_reference_completeness_requires_catalog_and_sources():
    """Полнота справочников учитывает ``catalog`` и ``sources`` (для авто-сидинга)."""
    base = {
        "aoi": 1,
        "aoi_with_geometry": 1,
        "sources": 1,
        "parameters": 1,
        "baseline": 1,
        "catalog": 1,
        "reference_import": 1,
    }
    assert repository._counts_complete(base) is True
    for key in ("catalog", "sources"):
        assert repository._counts_complete({**base, key: 0}) is False

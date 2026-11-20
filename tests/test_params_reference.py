"""Проверки разбора параметров методики и сборки справочников (ревью E4).

Покрывает то, что не должно доходить до API как 500: необязательные цены,
деление на ноль в ``44/0``, диапазоны обязательных параметров, строки
baseline, стабильность отпечатка справочников и битую геометрию AOI.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest
from shapely.geometry import Polygon
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.schemas.report import ReportStatus
from app.api.schemas.request import CalculateRequest
from app.core.baseline import (
    BaselineError,
    baseline_table_from_rows,
)
from app.core.params import params_from_values, parse_number
from app.core.reference import ReferenceData, ReferenceDataUnavailable
from app.db import models, repository
from app.db.base import Base
from app.service import calc_service
from conftest import requires_data

# Минимальный корректный набор обязательных параметров методики.
BASE_VALUES: dict[str, object] = {
    "CF_AGB": "0.47",
    "CO2_per_C": "44/12",
    "UNC_allowance": "0.10",
    "UNC_stop_ratio": "1.0",
    "BUF": "0.15",
    "LK": "0",
    "price_low": "500",
    "price_base": "1500",
    "price_high": "4000",
    "history_start_year": "2015",
    "history_end_year": "2019",
    "scenario_end_year": "2029",
}


def _values(**overrides: object) -> dict[str, object]:
    """Копия корректных параметров с подменой отдельных значений."""
    values = dict(BASE_VALUES)
    values.update(overrides)
    return values


def _valid_row(**overrides: object) -> dict[str, object]:
    """Строка baseline в форме ``repository.load_baseline``."""
    row: dict[str, object] = {
        "aoi_id": "AOI_1",
        "pool": "AGB",
        "year_start": 2019,
        "year_end": 2029,
        "stock_start_tc_ha": 100.0,
        "stock_end_tc_ha": 110.0,
        "rate_tc_ha_yr": 1.0,
        "reference_mean_start_year": 2015,
        "reference_mean_start_tc_ha": 90.0,
        "reference_mean_end_year": 2019,
        "reference_mean_end_tc_ha": 100.0,
    }
    row.update(overrides)
    return row


# --------------------------------------------------------------------------
# parse_number
# --------------------------------------------------------------------------


def test_parse_number_reads_ratio() -> None:
    """Отношение молярных масс разбирается как деление."""
    assert parse_number("44/12") == pytest.approx(44 / 12)
    assert parse_number(" 44/12 ") == pytest.approx(44 / 12)
    assert parse_number("0,5") == pytest.approx(0.5)


@pytest.mark.parametrize("raw", ["44/0", "1/0.0", "0/0", "1 / 0"])
def test_parse_number_division_by_zero_is_value_error(raw: str) -> None:
    """``.../0`` даёт ``ValueError`` с понятным текстом, а не ZeroDivisionError."""
    with pytest.raises(ValueError, match="делени"):
        parse_number(raw)


# --------------------------------------------------------------------------
# params_from_values: необязательные цены
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "   ",
        float("nan"),
        "nan",
        float("inf"),
        "inf",
        float("-inf"),
        -5,
        "-1",
        "abc",
        "44/0",
    ],
)
def test_invalid_price_means_not_set(raw: object) -> None:
    """Любое некорректное значение цены — «не задано» (NaN), без ValueError."""
    params = params_from_values(_values(price_low=raw))

    assert math.isnan(params.price_low)
    # Остальные цены не затронуты.
    assert params.price_base == pytest.approx(1500.0)
    assert params.price_high == pytest.approx(4000.0)


def test_missing_prices_are_not_set() -> None:
    """Отсутствующие ключи цен не роняют разбор параметров."""
    values = {
        key: value
        for key, value in BASE_VALUES.items()
        if key not in ("price_low", "price_base", "price_high")
    }

    params = params_from_values(values)

    assert math.isnan(params.price_low)
    assert math.isnan(params.price_base)
    assert math.isnan(params.price_high)


def test_valid_params_are_parsed() -> None:
    """Корректные обязательные параметры разбираются в числа."""
    params = params_from_values(BASE_VALUES)

    assert params.cf_agb == pytest.approx(0.47)
    assert params.c_to_co2 == pytest.approx(44 / 12)
    assert params.unc_threshold == pytest.approx(0.10)
    assert params.buffer_share == pytest.approx(0.15)
    assert params.lk == pytest.approx(0.0)
    assert params.price_low == pytest.approx(500.0)


def test_missing_required_parameter_fails() -> None:
    """Без обязательного параметра разбор невозможен."""
    values = dict(BASE_VALUES)
    values.pop("CF_AGB")

    with pytest.raises(KeyError, match="CF_AGB"):
        params_from_values(values)


@pytest.mark.parametrize(
    ("name", "raw"),
    [
        ("CF_AGB", "0"),
        ("CF_AGB", "-1"),
        ("CF_AGB", "nan"),
        ("CF_AGB", "abc"),
        ("CO2_per_C", "0"),
        ("CO2_per_C", "-12/1"),
        ("UNC_allowance", "1.5"),
        ("UNC_allowance", "-0.1"),
        ("UNC_stop_ratio", "0"),
        ("BUF", "1.1"),
        ("BUF", "-0.1"),
        ("LK", "-1"),
        ("history_start_year", "2015.5"),
        ("history_start_year", "0"),
        ("history_end_year", "abc"),
        ("scenario_end_year", "0"),
        ("scenario_end_year", "2010"),
        ("history_end_year", "2015"),
    ],
)
def test_invalid_required_parameter_fails(name: str, raw: str) -> None:
    """Невалидные обязательные параметры — ``ValueError``, не 500 и не дефолт."""
    with pytest.raises(ValueError):
        params_from_values(_values(**{name: raw}))


# --------------------------------------------------------------------------
# baseline_table_from_rows
# --------------------------------------------------------------------------


def test_baseline_rows_build_table() -> None:
    """Корректная строка даёт таблицу с историческими годами 2015–2019."""
    table = baseline_table_from_rows([_valid_row()])

    assert (table.hist_start, table.hist_end) == (2015, 2019)
    (row,) = table.rows("AOI_1", "AGB")
    assert row.year_start == 2019
    assert row.hist_end_mean == pytest.approx(100.0)


def test_baseline_without_rows_fails() -> None:
    with pytest.raises(BaselineError):
        baseline_table_from_rows([])


@pytest.mark.parametrize(
    "overrides",
    [
        {"aoi_id": ""},
        {"year_start": None},
        {"year_start": 2019.5},
        {"year_end": "abc"},
        {"reference_mean_start_year": "abc"},
        {"reference_mean_end_year": 2019.5},
        {"stock_start_tc_ha": "abc"},
        {"stock_end_tc_ha": None},
    ],
)
def test_baseline_invalid_year_or_field_fails(overrides: dict[str, object]) -> None:
    """Неверные годы/поля строки дают ``BaselineError``, а не ValueError/int()."""
    with pytest.raises(BaselineError):
        baseline_table_from_rows([_valid_row(**overrides)])


# --------------------------------------------------------------------------
# fingerprint
# --------------------------------------------------------------------------


def _square(offset: float = 0.0) -> Polygon:
    """Простой квадрат для отпечатка геометрии AOI."""
    return Polygon(
        [
            (offset, 0.0),
            (offset + 1.0, 0.0),
            (offset + 1.0, 1.0),
            (offset, 1.0),
            (offset, 0.0),
        ]
    )


def _reference(params: object, geometry: Polygon) -> ReferenceData:
    """``ReferenceData`` из готовых объектов (без файлов и БД)."""
    return ReferenceData(
        baseline_table=baseline_table_from_rows([_valid_row()]),
        params=params,  # type: ignore[arg-type]
        aoi_geometries={"AOI_1": geometry},
    )


def test_fingerprint_is_stable_for_same_content() -> None:
    """Повторная сборка из тех же значений даёт тот же отпечаток."""
    first = _reference(params_from_values(BASE_VALUES), _square())
    second = _reference(params_from_values(BASE_VALUES), _square())

    assert first.fingerprint() == second.fingerprint()


def test_fingerprint_changes_with_params_and_geometry() -> None:
    """Правка параметра или геометрии AOI меняет отпечаток."""
    base = _reference(params_from_values(BASE_VALUES), _square())

    changed_params = _reference(
        params_from_values(_values(CF_AGB="0.94")), _square()
    )
    changed_geometry = _reference(params_from_values(BASE_VALUES), _square(1.0))

    assert changed_params.fingerprint() != base.fingerprint()
    assert changed_geometry.fingerprint() != base.fingerprint()


# --------------------------------------------------------------------------
# Справочники: БД и CSV
# --------------------------------------------------------------------------


@pytest.fixture()
def session_factory() -> sessionmaker:
    """In-memory SQLite со схемой моделей (боевая БД не создаётся)."""
    engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    try:
        yield sessionmaker(bind=engine, expire_on_commit=False)
    finally:
        engine.dispose()


@pytest.fixture()
def seeded_session(session_factory: sessionmaker) -> Session:
    """Сессия с импортированными справочниками из ``app/data``."""
    with session_factory() as session:
        repository.ensure_reference_data(session=session)
        session.commit()
        yield session


def _request_for(data_dir: Path, aoi_id: str = "RU_TVER_01") -> CalculateRequest:
    """Запрос на расчёт по геометрии AOI из ``areas.geojson``."""
    payload = json.loads((data_dir / "areas.geojson").read_text(encoding="utf-8"))
    for feature in payload["features"]:
        if feature.get("properties", {}).get("aoi_id") == aoi_id:
            return CalculateRequest(
                geometry=feature["geometry"],
                year_start=2019,
                year_end=2024,
                aoi_ids=[aoi_id],
            )
    raise AssertionError(f"AOI {aoi_id} отсутствует в areas.geojson")


@requires_data
def test_from_db_fingerprint_stable_after_reimport(seeded_session: Session) -> None:
    """Повторный импорт тех же справочников не меняет отпечаток."""
    first = ReferenceData.from_db(seeded_session).fingerprint()

    repository.ensure_reference_data(session=seeded_session, force=True)
    seeded_session.commit()
    seeded_session.expire_all()

    assert ReferenceData.from_db(seeded_session).fingerprint() == first

    parameter = seeded_session.get(models.Parameter, "CF_AGB")
    assert parameter is not None
    parameter.value = "0.94"
    seeded_session.commit()
    seeded_session.expire_all()

    assert ReferenceData.from_db(seeded_session).fingerprint() != first


@requires_data
def test_from_db_skips_broken_geometry(seeded_session: Session, caplog) -> None:
    """Битый AOI пропускается с предупреждением, целые остаются."""
    broken = seeded_session.get(models.Aoi, "RU_TVER_01")
    assert broken is not None
    # Валидный JSON, но неподдерживаемый тип: load_polygon отвергает его.
    broken.geometry_geojson = json.dumps(
        {"type": "Circle", "coordinates": []}
    )
    seeded_session.commit()

    reference = ReferenceData.from_db(seeded_session)

    assert "RU_TVER_01" not in reference.aoi_geometries
    assert len(reference.aoi_geometries) == 3
    assert any("RU_TVER_01" in record.getMessage() for record in caplog.records)


@requires_data
def test_from_db_rejects_string_path_geometry(seeded_session: Session) -> None:
    """Геометрия-строка (путь) в БД не читается с диска и пропускается."""
    aoi = seeded_session.get(models.Aoi, "RU_TVER_01")
    assert aoi is not None
    aoi.geometry_geojson = json.dumps("app/data/areas.geojson")
    seeded_session.commit()

    reference = ReferenceData.from_db(seeded_session)

    assert "RU_TVER_01" not in reference.aoi_geometries
    assert len(reference.aoi_geometries) == 3


@requires_data
def test_from_db_all_geometry_broken_raises(seeded_session: Session) -> None:
    """Если все AOI битые — ``ReferenceDataUnavailable`` с причиной."""
    seeded_session.query(models.Aoi).update(
        {
            models.Aoi.geometry_geojson: json.dumps(
                {"type": "Circle", "coordinates": []}
            )
        }
    )
    seeded_session.commit()

    with pytest.raises(ReferenceDataUnavailable) as exc:
        ReferenceData.from_db(seeded_session)
    assert "геометрией" in exc.value.reason


def test_from_csv_non_object_areas_payload_is_error(tmp_path: Path) -> None:
    """areas.geojson с не-объектом (список) не роняет загрузку 500-й ошибкой."""
    (tmp_path / "areas.geojson").write_text(json.dumps([1, 2, 3]), encoding="utf-8")

    reference = ReferenceData.from_csv(data_dir=tmp_path)

    assert reference.aoi_geometries == {}
    assert reference.areas_error is not None
    assert "GeoJSON" in reference.areas_error


def _write_baseline(tmp_path: Path, text: str) -> None:
    """Пишет ``methodology/baseline.csv`` во временном каталоге данных."""
    methodology = tmp_path / "methodology"
    methodology.mkdir(parents=True, exist_ok=True)
    (methodology / "baseline.csv").write_text(text, encoding="utf-8")


def test_from_csv_empty_baseline_is_error_not_raise(tmp_path: Path) -> None:
    """Пустой baseline.csv — недоступность справочника, а не исключение."""
    _write_baseline(tmp_path, "")

    reference = ReferenceData.from_csv(data_dir=tmp_path)

    assert reference.baseline_table is None
    assert reference.baseline_error


def test_from_csv_baseline_without_aoi_id_is_error_not_raise(tmp_path: Path) -> None:
    """CSV без колонки ``aoi_id`` — причина недоступности, а не KeyError/500."""
    _write_baseline(
        tmp_path,
        "year_start,year_end,stock_start_tc_ha,stock_end_tc_ha,rate_tc_ha_yr,"
        "reference_mean_2015_tc_ha,reference_mean_2019_tc_ha\n"
        "2019,2029,100,110,1,90,100\n",
    )

    reference = ReferenceData.from_csv(data_dir=tmp_path)

    assert reference.baseline_table is None
    assert reference.baseline_error


def test_calculate_without_baseline_returns_failed_report(tmp_path: Path) -> None:
    """Недоступная базовая линия — failed-отчёт с причиной, без исключения."""
    geometry = {
        "type": "Polygon",
        "coordinates": [
            [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0], [0.0, 0.0]]
        ],
    }
    reference = ReferenceData(
        baseline_table=None,
        params=params_from_values(BASE_VALUES),
        aoi_geometries={"AOI_1": Polygon(geometry["coordinates"][0])},
        baseline_error="пустой baseline.csv",
    )
    request = CalculateRequest(geometry=geometry, year_start=2019, year_end=2024)

    report = calc_service.calculate(request, reference=reference, data_dir=tmp_path)

    assert report.status is ReportStatus.FAILED
    assert "базовой линии" in (report.status_reason or "")


@requires_data
def test_invalid_params_from_csv_give_reason_not_500(data_dir: Path) -> None:
    """Невалидные параметры не подменяются молча: причина видна в отчёте."""

    def broken_loader(path: str):
        raise ValueError("BUF должна быть в диапазоне 0..1")

    reference = ReferenceData.from_csv(data_dir=data_dir, params_loader=broken_loader)

    assert reference.params is None
    assert "BUF" in (reference.params_error or "")

    report = calc_service.calculate(
        _request_for(data_dir), reference=reference, data_dir=data_dir
    )

    assert report.status is not ReportStatus.OK
    reason = report.status_reason or ""
    assert "параметры методики недоступны" in reason
    assert "BUF" in reason

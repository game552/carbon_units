"""Тесты сквозного оркестратора расчёта (срез S10).

Проверяем семантику ``E_base``/``E_proj``/``Q``/``status`` на реальных
данных ``app/data``: успешный расчёт внутри наблюдений, сценарный прогноз,
выход за покрытие таблицы и полигон вне AOI. Тесты, которым нужны данные,
помечены ``requires_data`` и пропускаются на чистом клоне.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from shapely.geometry import box
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.schemas.report import Report, ReportStatus
from app.api.schemas.request import CalculateRequest
from app.core.params import load_params as load_methodology_params
from app.core.stock import YearlyStock
from app.db import repository
from app.db.base import Base
from app.service import calc_service
from app.service.calc_service import calculate, calculate_and_save
from conftest import requires_data
from scripts.carbon_units import calc_units

# Участки, по которым есть полный набор данных CCI 2019–2024.
AOI_IDS = ("RU_TVER_01", "RU_VOLOGDA_02", "RU_MORDOVIA_03", "RU_MORDOVIA_04")

# Полигон заведомо вне всех AOI проекта.
OUTSIDE_GEOMETRY = {
    "type": "Polygon",
    "coordinates": [[[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0], [0.0, 0.0]]],
}


def _aoi_geometry(data_dir: Path, aoi_id: str) -> dict[str, Any]:
    """Геометрия AOI из ``areas.geojson``."""
    payload = json.loads((data_dir / "areas.geojson").read_text(encoding="utf-8"))
    for feature in payload["features"]:
        if feature.get("properties", {}).get("aoi_id") == aoi_id:
            return feature["geometry"]
    raise AssertionError(f"AOI {aoi_id} отсутствует в areas.geojson")


def _request(
    geometry: dict[str, Any],
    year_start: int,
    year_end: int,
    aoi_ids: list[str] | None = None,
) -> CalculateRequest:
    """Валидированный запрос на расчёт."""
    return CalculateRequest(
        geometry=geometry,
        year_start=year_start,
        year_end=year_end,
        aoi_ids=aoi_ids,
    )


@pytest.fixture()
def session():
    """Сессия поверх in-memory SQLite (боевая БД не создаётся)."""
    engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        with factory() as sess:
            yield sess
    finally:
        engine.dispose()


@requires_data
def test_calculate_does_not_touch_database(monkeypatch, data_dir: Path):
    """Расчётная функция не обращается к репозиторию (сохранение — отдельно)."""
    from app.db import repository as db_repository

    def _forbidden(*args, **kwargs):
        raise AssertionError("расчёт не должен обращаться к БД")

    monkeypatch.setattr(db_repository, "save_calc", _forbidden)
    monkeypatch.setattr(db_repository, "get_calc", _forbidden)

    geometry = _aoi_geometry(data_dir, "RU_TVER_01")
    report = calculate(_request(geometry, 2019, 2024, ["RU_TVER_01"]))

    assert report.status is ReportStatus.OK


@requires_data
def test_outside_all_aoi_fails_with_zero_units(data_dir: Path):
    """Полигон вне AOI: failed, Q=0, причина по-русски, без фиктивных данных."""
    report = calculate(_request(OUTSIDE_GEOMETRY, 2019, 2024))

    assert report.status is ReportStatus.FAILED
    assert report.units.potential_units == 0
    assert report.status_reason
    assert "не пересекается" in report.status_reason
    # Данных нет — значит null/пусто, а не «ноль как измерение».
    assert report.stock.current_tc_ha is None
    assert report.yearly.points == []
    assert report.uncertainty.is_scenario is False


@requires_data
def test_out_of_table_coverage_skips_units(data_dir: Path):
    """2030 вне покрытия baseline.csv: единицы не считаются, статус failed."""
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")
    report = calculate(_request(geometry, 2019, 2030, ["RU_TVER_01"]))

    assert report.status is ReportStatus.FAILED
    assert report.units.potential_units == 0
    assert report.status_reason
    assert "2030" in report.status_reason
    assert "покрыт" in report.status_reason
    # failed здесь только из-за базовой линии: наблюдения остаются реальными.
    assert report.stock.current_tc_ha is not None
    assert report.yearly.points


@requires_data
def test_forecast_is_partial_and_scenario(data_dir: Path):
    """2019–2029: статус partial, причина про экстраполяцию, метка сценарности."""
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")
    report = calculate(_request(geometry, 2019, 2029, ["RU_TVER_01"]))

    assert report.status is ReportStatus.PARTIAL
    assert report.status_reason
    assert "CCI" in report.status_reason
    assert "2024" in report.status_reason
    assert report.uncertainty.label == "сценарный"
    assert report.uncertainty.is_scenario is True
    assert isinstance(report.units.potential_units, int)
    assert report.yearly.points[-1].year == 2029


@requires_data
def test_calculate_and_save_roundtrip(session, data_dir: Path):
    """Обёртка сохраняет отчёт, и он читается из БД без потерь."""
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")
    request = _request(geometry, 2019, 2024, ["RU_TVER_01"])

    returned = calculate_and_save(request, session)
    session.commit()

    stored = repository.get_calc(str(returned.calc_id), session=session)
    assert stored is not None
    assert stored["report"] == returned.model_dump(mode="json")
    assert Report.model_validate(stored["report"]).calc_id == returned.calc_id


@requires_data
def test_data_directory_is_not_modified(data_dir: Path):
    """Расчёт не создаёт БД и файлов внутри ``app/data``."""
    before = sorted(path.name for path in data_dir.iterdir())
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")
    calculate(_request(geometry, 2019, 2024, ["RU_TVER_01"]))
    after = sorted(path.name for path in data_dir.iterdir())

    assert before == after
    assert not (data_dir / "app.db").exists()


@pytest.fixture()
def clear_service_caches():
    """Сбрасывает кэши сервиса до и после теста (изоляция подмен)."""
    services = (
        calc_service._cached_changes,
        calc_service._cached_stock_series,
        calc_service._cached_uncertainty_range,
    )
    for cached in services:
        cached.cache_clear()
    try:
        yield
    finally:
        for cached in services:
            cached.cache_clear()


def _prepare_metadata_dir(tmp_path: Path, data_dir: Path) -> Path:
    """Каталог данных с метаданными методики, но без растров."""
    (tmp_path / "methodology").mkdir()
    shutil.copy(data_dir / "areas.geojson", tmp_path / "areas.geojson")
    for name in ("baseline.csv", "parameters.csv"):
        shutil.copy(
            data_dir / "methodology" / name, tmp_path / "methodology" / name
        )
    return tmp_path


@requires_data
def test_zero_duration_period_reports_reason(data_dir: Path):
    """year_start == year_end (dt=0): единиц нет, причина названа."""
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")
    report = calculate(_request(geometry, 2024, 2024, ["RU_TVER_01"]))

    assert report.status is ReportStatus.PARTIAL
    assert report.units.potential_units == 0
    assert report.status_reason
    assert "длительность" in report.status_reason


@requires_data
def test_unknown_aoi_is_reported_not_dropped(data_dir: Path):
    """Неизвестный AOI не выпадает молча: failed и причина с его именем."""
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")
    report = calculate(_request(geometry, 2019, 2024, ["RU_UNKNOWN_99"]))

    assert report.status is ReportStatus.FAILED
    assert report.units.potential_units == 0
    assert "RU_UNKNOWN_99" in report.status_reason
    assert "отсутствует" in report.status_reason


@requires_data
def test_requested_aoi_without_intersection_is_reported(data_dir: Path):
    """Запрошенный AOI без пересечения с полигоном: failed и причина."""
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")
    report = calculate(_request(geometry, 2019, 2024, ["RU_VOLOGDA_02"]))

    assert report.status is ReportStatus.FAILED
    assert "не пересекается с AOI RU_VOLOGDA_02" in report.status_reason


@requires_data
def test_partial_when_part_of_aoi_is_missing(data_dir: Path):
    """Одна часть посчитана, другая запрошена зря → partial с причиной."""
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")
    report = calculate(
        _request(geometry, 2019, 2024, ["RU_TVER_01", "RU_UNKNOWN_99"])
    )

    assert report.status is ReportStatus.PARTIAL
    assert "RU_UNKNOWN_99" in report.status_reason


@requires_data
def test_zero_units_reason_present_when_status_ok(data_dir: Path):
    """Q=0 при status=ok: причина (R ≤ 0) сохраняется в status_reason."""
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")
    report = calculate(_request(geometry, 2019, 2024, ["RU_TVER_01"]))

    assert report.status is ReportStatus.OK
    assert report.units.potential_units == 0
    assert report.status_reason
    assert "R ≤ 0" in report.status_reason


def test_reference_units_q395_unchanged() -> None:
    """Контрольный пример Q = 395 не сломан правками сервиса."""
    e_proj = -689.333
    r = -172.333 - e_proj
    lower = e_proj - 0.2 * r
    upper = e_proj + 0.2 * r

    result = calc_units(100.0, 3, -172.333, e_proj, 0.0, lower, upper)

    assert result.Q == 395


@requires_data
def test_forecast_uncertainty_not_narrower(data_dir: Path):
    """U-L на 2019–2029 не меньше, чем на 2019–2024 (линейный рост SD)."""
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")
    observed = calculate(_request(geometry, 2019, 2024, ["RU_TVER_01"]))
    forecast = calculate(_request(geometry, 2019, 2029, ["RU_TVER_01"]))

    width_observed = observed.uncertainty.upper - observed.uncertainty.lower
    width_forecast = forecast.uncertainty.upper - forecast.uncertainty.lower
    assert width_forecast >= width_observed
    assert forecast.uncertainty.is_scenario is True


@requires_data
def test_forecast_sd_scale_uses_forecast_period(data_dir: Path):
    """SD прогноза масштабируется по фактическому периоду, а не от 2019.

    2025–2029 — прогноз на 4 года: ширина ≈ 0.8× от наблюдений 2019–2024,
    2019–2029 — 10 лет: ровно 2× (раньше 2025–2029 давал 2×, что завышало
    интервал при ``year_start > 2019``).
    """
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")
    observed = calculate(_request(geometry, 2019, 2024, ["RU_TVER_01"]))
    short = calculate(_request(geometry, 2025, 2029, ["RU_TVER_01"]))
    full = calculate(_request(geometry, 2019, 2029, ["RU_TVER_01"]))

    def width(report) -> float:
        return report.uncertainty.upper - report.uncertainty.lower

    assert width(observed) > 0.0
    assert width(short) == pytest.approx(0.8 * width(observed), rel=1e-9)
    assert width(full) == pytest.approx(2.0 * width(observed), rel=1e-9)


@requires_data
def test_no_observations_is_not_scenario(tmp_path: Path, data_dir: Path):
    """Нет CCI вовсе: диапазон не сценарный, «нет данных», пустые точки."""
    local_dir = _prepare_metadata_dir(tmp_path, data_dir)
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")
    report = calculate(
        _request(geometry, 2019, 2024, ["RU_TVER_01"]), data_dir=local_dir
    )

    assert report.status is ReportStatus.PARTIAL
    assert report.uncertainty.is_scenario is False
    assert report.uncertainty.label == "нет данных"
    assert report.uncertainty.lower == 0.0
    assert report.uncertainty.upper == 0.0
    assert report.stock.current_tc_ha is None
    assert report.yearly.points == []
    assert report.units.potential_units == 0


def test_bare_geometry_in_areas_file_is_rejected(tmp_path: Path):
    """«Голая» геометрия без Feature/aoi_id — явная ошибка, а не пустой AOI."""
    (tmp_path / "areas.geojson").write_text(
        json.dumps(
            {
                "type": "Polygon",
                "coordinates": [[[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 0.0]]],
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="FeatureCollection или Feature"):
        calc_service._load_aoi_geometries(tmp_path, None)


def test_projected_stock_is_clamped_before_delta():
    """Сценарий уходит в минус: stock клампится, delta = разность stock."""
    area_ha = 100.0
    totals = {
        2019: 1000.0,
        2020: 1000.0,
        2021: 1000.0,
        2022: 1000.0,
        2023: 1000.0,
        2024: 5.0,
    }
    series = {
        year: YearlyStock(
            year=year,
            area_ha=area_ha,
            agb_t_ha=total / area_ha,
            carbon_tc_ha=total / area_ha,
            sd_agb_t_ha=0.0,
            sd_carbon_tc_ha=0.0,
            total_tc=total,
        )
        for year, total in totals.items()
    }
    part = calc_service._PartData(
        aoi_id="SYNTH",
        geometry=box(0.0, 0.0, 1.0, 1.0),
        area_ha=area_ha,
        series=series,
    )
    # Наблюдаемый тренд резко отрицательный: 2025–2026 уходят ниже нуля.
    part.growth = (series[2024].carbon_tc_ha - series[2019].carbon_tc_ha) / 5

    yearly = calc_service._build_yearly(
        [part],
        {"SYNTH": [series[year] for year in sorted(series)]},
        2026,
        calc_service.Params(),
        extend=True,
    )
    by_year = {point.year: point for point in yearly.points}

    assert by_year[2025].stock_tc_ha == 0.0
    assert by_year[2026].stock_tc_ha == 0.0
    for year in (2025, 2026):
        assert by_year[year].delta_tc_ha == pytest.approx(
            by_year[year].stock_tc_ha - by_year[year - 1].stock_tc_ha
        )
    # До клампа delta была бы −1.99 т C/га, а не −0.05.
    assert by_year[2025].delta_tc_ha == pytest.approx(-0.05)


@requires_data
def test_calculate_uses_given_data_dir_and_cf(
    tmp_path: Path, data_dir: Path, monkeypatch, clear_service_caches
):
    """calculate(data_dir=...) читает именно этот каталог и CF из параметров."""
    local_dir = _prepare_metadata_dir(tmp_path, data_dir)
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")
    stock_calls: list[dict[str, Any]] = []
    unc_calls: list[dict[str, Any]] = []

    def fake_stock(aoi_id, years=None, *, polygon=None, data_dir=None, cf=None):
        stock_calls.append(
            {"aoi_id": aoi_id, "data_dir": data_dir, "cf": cf, "polygon": polygon}
        )
        return [
            YearlyStock(
                year=int(year),
                area_ha=1000.0,
                agb_t_ha=100.0,
                carbon_tc_ha=100.0 * float(cf),
                sd_agb_t_ha=0.0,
                sd_carbon_tc_ha=0.0,
                total_tc=100.0 * float(cf) * 1000.0,
            )
            for year in years
        ]

    def fake_uncertainty(aoi_id, year_start, year_end, **kwargs):
        unc_calls.append(
            {"aoi_id": aoi_id, "data_dir": kwargs.get("data_dir"), "cf": kwargs.get("cf")}
        )
        return {"lower": 0.0, "upper": 0.0, "mid": 0.0, "sd_e": 0.0, "k": 2.0}

    monkeypatch.setattr(calc_service, "stock_series", fake_stock)
    monkeypatch.setattr(calc_service, "uncertainty_range", fake_uncertainty)

    report = calculate(_request(geometry, 2019, 2024, ["RU_TVER_01"]), data_dir=local_dir)

    assert report.status is ReportStatus.OK
    assert stock_calls and unc_calls
    assert stock_calls[0]["data_dir"] == str(local_dir)
    assert unc_calls[0]["data_dir"] == str(local_dir)
    assert stock_calls[0]["cf"] == pytest.approx(0.47)
    assert unc_calls[0]["cf"] == pytest.approx(0.47)
    assert report.params.cf_agb == pytest.approx(0.47)


@requires_data
def test_cf_agb_from_params_changes_result(
    data_dir: Path, monkeypatch, clear_service_caches
):
    """Изменение CF_AGB в parameters.csv меняет запас в отчёте."""
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")
    original = load_methodology_params(str(data_dir / "methodology" / "parameters.csv"))

    def fake_stock(aoi_id, years=None, *, polygon=None, data_dir=None, cf=None):
        return [
            YearlyStock(
                year=int(year),
                area_ha=100.0,
                agb_t_ha=100.0,
                carbon_tc_ha=100.0 * float(cf),
                sd_agb_t_ha=0.0,
                sd_carbon_tc_ha=0.0,
                total_tc=100.0 * float(cf) * 100.0,
            )
            for year in years
        ]

    def fake_uncertainty(aoi_id, year_start, year_end, **kwargs):
        return {"lower": 0.0, "upper": 0.0, "mid": 0.0, "sd_e": 0.0, "k": 2.0}

    monkeypatch.setattr(calc_service, "stock_series", fake_stock)
    monkeypatch.setattr(calc_service, "uncertainty_range", fake_uncertainty)

    request = _request(geometry, 2019, 2024, ["RU_TVER_01"])
    baseline_report = calculate(request)
    baseline_stock = baseline_report.stock.current_tc_ha

    doubled = replace(original, cf_agb=original.cf_agb * 2)
    monkeypatch.setattr(calc_service, "load_params", lambda path: doubled)
    calc_service._cached_stock_series.cache_clear()
    calc_service._cached_uncertainty_range.cache_clear()

    doubled_report = calculate(request)

    assert baseline_stock is not None
    assert doubled_report.stock.current_tc_ha == pytest.approx(baseline_stock * 2)
    assert doubled_report.params.cf_agb == pytest.approx(original.cf_agb * 2)


@requires_data
def test_raster_oserror_becomes_status_reason(
    data_dir: Path, monkeypatch, clear_service_caches
):
    """OSError при чтении растров — partial с причиной, а не 500."""
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")

    def failing_stock(aoi_id, years=None, **kwargs):
        raise OSError("диск недоступен")

    monkeypatch.setattr(calc_service, "stock_series", failing_stock)

    report = calculate(_request(geometry, 2019, 2024, ["RU_TVER_01"]))

    assert report.status is ReportStatus.PARTIAL
    assert "ESA CCI Biomass" in (report.status_reason or "")
    assert "диск недоступен" in (report.status_reason or "")


def test_calc_service_exports() -> None:
    """Модуль экспортирует ровно расчёт и сохраняющую обёртку."""
    assert set(calc_service.__all__) == {"calculate", "calculate_and_save"}

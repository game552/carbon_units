"""Тесты сквозного оркестратора расчёта (срез S10).

Проверяем семантику ``E_base``/``E_proj``/``Q``/``status`` на реальных
данных ``app/data``: успешный расчёт внутри наблюдений, сценарный прогноз,
выход за покрытие таблицы и полигон вне AOI. Тесты, которым нужны данные,
помечены ``requires_data`` и пропускаются на чистом клоне.
"""

from __future__ import annotations

import json
import logging
import shutil
from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError
from shapely.geometry import box
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.schemas.report import Report, ReportStatus, UncertaintyInfo
from app.api.schemas.request import CalculateRequest
from app.core.baseline import load_baseline_table
from app.core.catalog import sha256_file
from app.core.geometry import load_polygon, polygon_area_ha
from app.core.params import load_params as load_methodology_params
from app.core.reference import ReferenceData
from app.core.stock import YearlyStock, stock_series
from app.db import repository
from app.db.base import Base
from app.service import calc_service
from app.service.calc_service import calculate, calculate_and_save
from conftest import requires_data
from scripts.carbon_units import Params, Part, baseline_emissions, calc_units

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
    # Причина конкретна: период вне горизонта методики, а не общий отказ.
    assert "вне покрытия базовой линии методики" in report.status_reason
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
@pytest.mark.parametrize("year_start,year_end", [(2019, 2020), (2020, 2022)])
def test_yearly_series_matches_requested_period(
    data_dir: Path, year_start: int, year_end: int
):
    """Годовой ряд и накопленное считаются только за запрошенный период."""
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")
    report = calculate(_request(geometry, year_start, year_end, ["RU_TVER_01"]))

    assert [point.year for point in report.yearly.points] == list(
        range(year_start, year_end + 1)
    )
    first = report.yearly.points[0]
    assert first.delta_tc_ha == 0.0
    assert first.emissions_t_co2e == 0.0
    assert report.yearly.cumulative_delta_tc_ha == pytest.approx(
        report.yearly.points[-1].stock_tc_ha - report.yearly.points[0].stock_tc_ha
    )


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
def test_cached_changes_key_uses_geometry_digest(clear_service_caches, monkeypatch):
    """В ключе кэша — SHA-256 WKB, а не много мегабайт исходной геометрии."""
    from shapely.geometry import Polygon

    monkeypatch.setattr(calc_service, "changes_features", lambda *a, **k: [])
    polygon = Polygon([(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)])
    calc_service._cached_changes("A", polygon.wkb_hex, "/tmp", 0.47)

    keys = list(calc_service._CHANGES_CACHE)
    assert len(keys) == 1
    assert len(keys[0][1]) == 64
    assert keys[0][1] != polygon.wkb_hex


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
def test_sources_always_include_methodology_files(
    tmp_path: Path, data_dir: Path
):
    """Каталог только с AOI-строками: оба файла методики всё равно в sources."""
    local_dir = _prepare_metadata_dir(tmp_path, data_dir)
    catalog = tmp_path / "file_catalog.csv"
    catalog.write_text(
        "relative_path,aoi_id,size_bytes,sha256\n"
        f"RU_TVER_01/CCI_Biomass_2019.tif,RU_TVER_01,1,{'a' * 64}\n"
        f"RU_TVER_01/CCI_Biomass_2024.tif,RU_TVER_01,1,{'b' * 64}\n",
        encoding="utf-8",
    )
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")

    report = calculate(
        _request(geometry, 2019, 2024, ["RU_TVER_01"]),
        data_dir=local_dir,
        catalog_path=catalog,
    )

    by_name = {source.name: source for source in report.sources}
    baseline_name = "Базовая линия методики (baseline.csv)"
    params_name = "Параметры методики (parameters.csv)"
    assert baseline_name in by_name
    assert params_name in by_name
    # Хеши взяты по самим файлам методики, а не подставлены заглушкой.
    assert by_name[baseline_name].sha256 == sha256_file(
        local_dir / "methodology" / "baseline.csv"
    )
    assert by_name[params_name].sha256 == sha256_file(
        local_dir / "methodology" / "parameters.csv"
    )
    assert by_name[baseline_name].version == "1.0"
    assert by_name[params_name].version == "1.0"
    # Записи не дублируются: каждый источник встречается один раз.
    names = [source.name for source in report.sources]
    assert len(names) == len(set(names))


@requires_data
def test_methodology_sources_prefer_catalog_without_duplicates(
    tmp_path: Path, data_dir: Path
):
    """Строка каталога для baseline.csv используется без дублирования."""
    local_dir = _prepare_metadata_dir(tmp_path, data_dir)
    baseline_sha = sha256_file(local_dir / "methodology" / "baseline.csv")
    catalog = tmp_path / "file_catalog.csv"
    catalog.write_text(
        "relative_path,aoi_id,size_bytes,sha256,product_version,"
        "retrieved_or_created_date\n"
        f"RU_TVER_01/CCI_Biomass_2019.tif,RU_TVER_01,1,{'c' * 64},7.0,2025-01-15\n"
        f"methodology/baseline.csv,,1,{baseline_sha},2024-09,2025-01-15\n",
        encoding="utf-8",
    )
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")

    report = calculate(
        _request(geometry, 2019, 2024, ["RU_TVER_01"]),
        data_dir=local_dir,
        catalog_path=catalog,
    )

    baseline_entries = [
        source
        for source in report.sources
        if source.name == "Базовая линия методики (baseline.csv)"
    ]
    params_entries = [
        source
        for source in report.sources
        if source.name == "Параметры методики (parameters.csv)"
    ]
    assert len(baseline_entries) == 1
    # Метаданные каталога (версия/дата) сохраняются, хеш — из каталога.
    assert baseline_entries[0].version == "2024-09"
    assert baseline_entries[0].sha256 == baseline_sha
    assert baseline_entries[0].date == date(2025, 1, 15)
    # Параметров нет в каталоге — они всё равно попадают в sources один раз.
    assert len(params_entries) == 1
    assert params_entries[0].version == "1.0"


@pytest.mark.parametrize(
    ("year_start", "year_end"),
    [(2024, 2024), (2024, 2023)],
)
def test_non_positive_period_rejected_by_validation(year_start: int, year_end: int):
    """year_end <= year_start: ошибка валидации запроса, а не partial-отчёт."""
    with pytest.raises(ValidationError):
        _request(OUTSIDE_GEOMETRY, year_start, year_end)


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
        2019,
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

    # Тексты методики не закрепляют 0,47: подставляется фактический CF.
    baseline_text = " ".join(
        [baseline_report.methodology.method, *baseline_report.methodology.assumptions]
    )
    doubled_text = " ".join(
        [doubled_report.methodology.method, *doubled_report.methodology.assumptions]
    )
    assert "0,47" in baseline_text
    assert "0,94" in doubled_text
    assert "0,47" not in doubled_text


@requires_data
def test_changes_receive_cf_and_geometry(
    data_dir: Path, monkeypatch, clear_service_caches
):
    """Сервис передаёт CF_AGB методики и включает геометрию изменений."""
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")
    captured: dict[str, Any] = {}
    original = calc_service.changes_features

    def spy(*args, **kwargs):
        captured.update(kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(calc_service, "changes_features", spy)

    report = calculate(_request(geometry, 2019, 2024, ["RU_TVER_01"]))

    assert captured.get("cf_agb") == pytest.approx(report.params.cf_agb)
    assert captured.get("include_geometry") is True


@requires_data
def test_changes_geojson_geometry_matches_area(data_dir: Path):
    """У фич изменений есть геометрия, её площадь равна ``properties.area_ha``."""
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")
    report = calculate(_request(geometry, 2019, 2024, ["RU_TVER_01"]))

    features = report.changes_geojson.features
    assert features, "у Твери ожидались изменения dNBR"
    for feature in features:
        assert feature.geometry is not None
        assert feature.geometry.type in ("Polygon", "MultiPolygon")
        polygon = load_polygon(feature.geometry.model_dump())
        assert polygon_area_ha(polygon) == pytest.approx(
            feature.properties.area_ha, rel=1e-3
        )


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


@requires_data
def test_changes_failure_is_visible_and_calc_stays_valid(
    data_dir: Path, monkeypatch, clear_service_caches, caplog
):
    """Сбой анализа изменений виден в причине, но не ломает расчёт единиц."""
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")

    def boom(*args, **kwargs):
        raise RuntimeError("растр изменений повреждён")

    monkeypatch.setattr(calc_service, "changes_features", boom)

    with caplog.at_level(logging.WARNING, logger=calc_service.__name__):
        report = calculate(_request(geometry, 2019, 2024, ["RU_TVER_01"]))

    # Вспомогательный слой не понижает статус и не обнуляет единицы.
    assert report.status is ReportStatus.OK
    assert report.units.potential_units >= 0
    assert report.changes_geojson.features == []
    assert "анализ изменений недоступен" in (report.status_reason or "")
    assert "растр изменений повреждён" in (report.status_reason or "")
    assert "Traceback" not in (report.status_reason or "")
    # Ошибка залогирована, а не проглочена молча.
    assert any(
        "анализ изменений недоступен" in record.getMessage()
        for record in caplog.records
    )


@requires_data
def test_params_fallback_keeps_changes_reason(
    data_dir: Path, monkeypatch, clear_service_caches
):
    """Откат на дефолтные параметры не затирает причину сбоя изменений."""
    def broken_loader(path: str):
        raise ValueError("BUF должна быть в диапазоне 0..1")

    reference = ReferenceData.from_csv(data_dir=data_dir, params_loader=broken_loader)

    def boom(*args, **kwargs):
        raise RuntimeError("нет слоя изменений")

    monkeypatch.setattr(calc_service, "changes_features", boom)

    geometry = _aoi_geometry(data_dir, "RU_TVER_01")
    report = calculate(
        _request(geometry, 2019, 2024, ["RU_TVER_01"]),
        reference=reference,
        data_dir=data_dir,
    )

    assert report.status is ReportStatus.PARTIAL
    reason = report.status_reason or ""
    assert "параметры методики недоступны" in reason
    assert "анализ изменений недоступен" in reason


@requires_data
def test_changes_failure_is_not_cached(
    data_dir: Path, monkeypatch, clear_service_caches
):
    """Временный сбой изменений не кэшируется: следующий расчёт успешен."""
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")
    original = calc_service.changes_features
    calls = {"count": 0}

    def flaky(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("временный сбой изменений")
        return original(*args, **kwargs)

    monkeypatch.setattr(calc_service, "changes_features", flaky)

    first = calculate(_request(geometry, 2019, 2024, ["RU_TVER_01"]))
    second = calculate(_request(geometry, 2019, 2024, ["RU_TVER_01"]))

    assert "анализ изменений недоступен" in (first.status_reason or "")
    assert "анализ изменений недоступен" not in (second.status_reason or "")
    assert calls["count"] == 2
    assert second.changes_geojson.features


@requires_data
def test_changes_reason_not_duplicated_when_partial(
    tmp_path: Path, data_dir: Path, monkeypatch, clear_service_caches
):
    """При partial причина про изменения добавляется один раз, не дублируется."""
    local_dir = _prepare_metadata_dir(tmp_path, data_dir)
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")

    def boom(*args, **kwargs):
        raise RuntimeError("нет слоя изменений")

    monkeypatch.setattr(calc_service, "changes_features", boom)

    report = calculate(
        _request(geometry, 2019, 2024, ["RU_TVER_01"]), data_dir=local_dir
    )

    assert report.status is ReportStatus.PARTIAL
    reason = report.status_reason or ""
    assert reason.count("анализ изменений недоступен") == 1


def _similar(got: float | None, expected: float | None) -> bool:
    """Совпадение с учётом ``None`` (``pytest.approx`` его не принимает)."""
    if expected is None:
        return got is None
    return got is not None and got == pytest.approx(expected)


@requires_data
def test_units_1_2_metrics_match_formulas(data_dir: Path):
    """Метрики 1.2 выводятся из E_proj/Result без изменения формул."""
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")
    request = _request(geometry, 2019, 2024, ["RU_TVER_01"])
    report = calculate(request)
    units = report.units
    area = report.input.area_ha
    dt = request.year_end - request.year_start
    c_to_co2 = report.params.c_to_co2

    # E_proj считаем независимо: по наблюдаемому ряду CCI 2019–2024.
    rows = stock_series(
        "RU_TVER_01",
        range(2019, 2025),
        polygon=load_polygon(geometry),
        data_dir=data_dir,
        cf=report.params.cf_agb,
    )
    e_proj = -(rows[-1].total_tc - rows[0].total_tc) * c_to_co2

    assert units.delta_c_tc_total == pytest.approx(-e_proj / c_to_co2)
    assert units.delta_c_tc_ha == pytest.approx(units.delta_c_tc_total / area)
    assert units.e_t_co2e_ha_yr == pytest.approx(e_proj / (area * dt))
    # Знаки: выбросы и изменение запаса всегда противоположны.
    assert (units.e_t_co2e_ha_yr < 0) == (e_proj < 0)
    assert (units.delta_c_tc_total > 0) == (e_proj < 0)

    # R/H/H_R/UNC сверяем с тем же calc_units на независимо собранных входах.
    table = load_baseline_table(str(data_dir / "methodology" / "baseline.csv"))
    params = Params(
        c_to_co2=c_to_co2,
        unc_threshold=report.params.unc_threshold,
        buffer_share=report.params.buffer_share,
        cf_agb=report.params.cf_agb,
        unc_stop_ratio=report.params.unc_stop_ratio,
        lk=report.params.lk,
    )
    e_base = baseline_emissions([Part("RU_TVER_01", area, 2019, 2024)], table, params)
    expected = calc_units(
        area,
        dt,
        e_base,
        e_proj,
        params.lk,
        report.uncertainty.lower,
        report.uncertainty.upper,
        params,
    )

    assert units.potential_units == expected.Q
    assert units.r_t_co2e == pytest.approx(expected.R)
    assert units.h_t_co2e == pytest.approx(expected.H)
    assert _similar(units.h_over_r, expected.HR)
    assert _similar(units.unc_share, expected.UNC)

    # Стоимость: Q * цена сценария (при Q=0 — 0.0, цены из parameters.csv).
    for field, price in (
        ("v_low_rub", report.params.price_low),
        ("v_base_rub", report.params.price_base),
        ("v_high_rub", report.params.price_high),
    ):
        assert price is not None
        assert getattr(units, field) == pytest.approx(expected.Q * price)

    # Старые поля 1.1 не сломаны.
    assert report.schema_version == "1.2"
    assert units.agb == "т C"
    assert isinstance(units.potential_units, int)

    # Пригодная площадь: данные CCI покрывают участок, доля в 0..1.
    assert report.stock.suitable_area_ha is not None
    assert 0.0 < report.stock.suitable_area_ha <= area * 1.01
    assert report.stock.suitable_data_share == pytest.approx(
        min(1.0, report.stock.suitable_area_ha / area)
    )
    assert 0.0 <= report.stock.suitable_data_share <= 1.0


@requires_data
def test_metrics_computed_without_uncertainty(
    data_dir: Path, monkeypatch, clear_service_caches
):
    """Без сценарного диапазона метрики E/ΔC считаются, R/H/UNC/V — None."""
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")
    request = _request(geometry, 2019, 2024, ["RU_TVER_01"])

    def failing_uncertainty(*args, **kwargs):
        raise ValueError("SD недоступна")

    monkeypatch.setattr(calc_service, "uncertainty_range", failing_uncertainty)

    report = calculate(request)
    units = report.units
    area = report.input.area_ha
    dt = request.year_end - request.year_start

    assert report.uncertainty.is_scenario is False
    assert units.potential_units == 0

    rows = stock_series(
        "RU_TVER_01",
        range(2019, 2025),
        polygon=load_polygon(geometry),
        data_dir=data_dir,
        cf=report.params.cf_agb,
    )
    e_proj = -(rows[-1].total_tc - rows[0].total_tc) * report.params.c_to_co2

    assert units.e_t_co2e_ha_yr == pytest.approx(e_proj / (area * dt))
    assert units.delta_c_tc_total == pytest.approx(-e_proj / report.params.c_to_co2)
    assert units.delta_c_tc_ha == pytest.approx(units.delta_c_tc_total / area)

    # Величины, требующие [L, U], остаются пустыми, а не нулевыми.
    for name in ("r_t_co2e", "h_t_co2e", "h_over_r", "unc_share"):
        assert getattr(units, name) is None
    for name in ("v_low_rub", "v_base_rub", "v_high_rub"):
        assert getattr(units, name) is None


@requires_data
def test_forecast_yearly_extends_without_units(
    data_dir: Path, monkeypatch, clear_service_caches
):
    """Прогноз продлевает ряд до year_end, даже если единицы не посчитались."""
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")

    def failing_uncertainty(*args, **kwargs):
        raise ValueError("SD недоступна")

    monkeypatch.setattr(calc_service, "uncertainty_range", failing_uncertainty)

    report = calculate(_request(geometry, 2019, 2029, ["RU_TVER_01"]))

    assert report.units.potential_units == 0
    assert report.uncertainty.is_scenario is False
    assert [point.year for point in report.yearly.points] == list(
        range(2019, 2030)
    )
    assert report.yearly.points[-1].year == 2029


@requires_data
def test_invalid_prices_do_not_break_report(
    data_dir: Path, monkeypatch, clear_service_caches
):
    """Отрицательная/NaN цена в parameters.csv — None в отчёте, а не 500."""
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")
    original = load_methodology_params(
        str(data_dir / "methodology" / "parameters.csv")
    )
    broken = replace(
        original,
        price_low=-1.0,
        price_base=float("nan"),
        price_high=500.0,
    )
    monkeypatch.setattr(calc_service, "load_params", lambda path: broken)

    report = calculate(_request(geometry, 2019, 2024, ["RU_TVER_01"]))

    assert report.params.price_low is None
    assert report.params.price_base is None
    assert report.params.price_high == pytest.approx(500.0)
    assert report.units.v_low_rub is None
    assert report.units.v_base_rub is None
    # Q = 0, поэтому стоимость по корректной цене — 0.0.
    assert report.units.v_high_rub == 0.0


@requires_data
def test_invalid_change_geometry_does_not_break_calc(
    data_dir: Path, monkeypatch
):
    """Некорректная геометрия change-фичи не роняет расчёт, причина видна."""
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")
    feature = {
        "properties": {
            "area_ha": 1.0,
            "date_min": "2020-01-01",
            "date_max": "2020-02-01",
            "delta_c_tc": 1.0,
            "share_of_total": 0.1,
            "cause_status": "confirmed",
            "evidence": [],
        },
        # GeoJsonGeometry допускает только Polygon/MultiPolygon.
        "geometry": {"type": "Point", "coordinates": [0.0, 0.0]},
    }
    monkeypatch.setattr(calc_service, "_cached_changes", lambda *a, **k: (feature,))

    report = calculate(_request(geometry, 2019, 2024, ["RU_TVER_01"]))

    assert report.status is ReportStatus.OK
    assert report.changes_geojson.features == []
    assert "геометри" in (report.status_reason or "")


@requires_data
def test_exception_paths_not_leaked_into_report(
    data_dir: Path, monkeypatch, clear_service_caches, caplog
):
    """Абсолютные пути из исключений остаются в логе, в отчёт идёт basename."""
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")
    full_path = str(data_dir / "RU_TVER_01" / "CCI_Biomass_2019.tif")

    def failing_stock(aoi_id, years=None, **kwargs):
        raise OSError(f"нет файла {full_path}")

    monkeypatch.setattr(calc_service, "stock_series", failing_stock)

    with caplog.at_level(logging.WARNING, logger=calc_service.__name__):
        report = calculate(_request(geometry, 2019, 2024, ["RU_TVER_01"]))

    reason = report.status_reason or ""
    assert full_path not in reason
    assert "CCI_Biomass_2019.tif" in reason
    assert any(full_path in record.getMessage() for record in caplog.records)


def test_units_costs_from_scenario_prices():
    """V = Q * цена; при Q=0 — 0.0; без цены сценария — None."""
    e_proj = -689.333
    r = -172.333 - e_proj
    uncertainty = UncertaintyInfo(
        lower=e_proj - 0.2 * r,
        upper=e_proj + 0.2 * r,
    )
    methodology = SimpleNamespace(
        price_low=500.0, price_base=1500.0, price_high=4000.0
    )

    units, result = calc_service._units_info(
        area_ha=100.0,
        dt=3,
        e_base=-172.333,
        e_proj=e_proj,
        uncertainty=uncertainty,
        params=Params(),
        methodology=methodology,
    )

    assert result.Q == 395
    assert units.v_low_rub == pytest.approx(395 * 500.0)
    assert units.v_base_rub == pytest.approx(395 * 1500.0)
    assert units.v_high_rub == pytest.approx(395 * 4000.0)
    assert units.h_over_r == pytest.approx(0.2)
    assert units.unc_share == pytest.approx(0.1)

    no_prices = SimpleNamespace(price_low=None, price_base=None, price_high=None)
    bare, _ = calc_service._units_info(
        area_ha=100.0,
        dt=3,
        e_base=-172.333,
        e_proj=e_proj,
        uncertainty=uncertainty,
        params=Params(),
        methodology=no_prices,
    )
    assert bare.v_low_rub is None
    assert bare.v_base_rub is None
    assert bare.v_high_rub is None

    # Q = 0: стоимость 0.0, а не None (цены известны).
    zero, zero_result = calc_service._units_info(
        area_ha=100.0,
        dt=3,
        e_base=e_proj,
        e_proj=e_proj,
        uncertainty=uncertainty,
        params=Params(),
        methodology=methodology,
    )
    assert zero_result.Q == 0
    assert zero.v_low_rub == 0.0
    assert zero.v_base_rub == 0.0
    assert zero.v_high_rub == 0.0


@requires_data
def test_large_area_warns_without_failing(data_dir: Path):
    """Площадь > 2000 га: предупреждение, но статус не failed из-за площади."""
    geoms = [_aoi_geometry(data_dir, aoi_id) for aoi_id in AOI_IDS]
    multi = {
        "type": "MultiPolygon",
        "coordinates": [geometry["coordinates"] for geometry in geoms],
    }
    report = calculate(_request(multi, 2019, 2024, list(AOI_IDS)))

    assert report.input.area_ha > 2000
    assert report.warnings
    assert "2000" in report.warnings[0]
    assert "осторожностью" in report.warnings[0]
    # Предупреждение — оговорка, а не отказ: расчёт полный.
    assert report.status is ReportStatus.OK
    assert report.units.potential_units >= 0


@requires_data
def test_small_aoi_has_no_area_warning_and_methodology(data_dir: Path):
    """Участок < 2000 га: предупреждений нет; методика заполнена."""
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")
    report = calculate(_request(geometry, 2019, 2024, ["RU_TVER_01"]))

    assert report.input.area_ha <= 2000
    assert report.warnings == []
    assert report.methodology is not None
    assert report.methodology.assumptions
    assert report.methodology.limitations
    assert report.methodology.disclaimer


@requires_data
def test_failed_report_keeps_r_h_and_costs_empty(data_dir: Path):
    """При failed (без покрытия baseline) E/ΔC есть, R/H/UNC/V — None."""
    geometry = _aoi_geometry(data_dir, "RU_TVER_01")
    report = calculate(_request(geometry, 2019, 2030, ["RU_TVER_01"]))

    assert report.status is ReportStatus.FAILED
    # E_proj выводится из наблюдений/тренда и не зависит от покрытия базы.
    for name in ("e_t_co2e_ha_yr", "delta_c_tc_total", "delta_c_tc_ha"):
        assert getattr(report.units, name) is not None
    for name in (
        "r_t_co2e",
        "h_t_co2e",
        "h_over_r",
        "unc_share",
        "v_low_rub",
        "v_base_rub",
        "v_high_rub",
    ):
        assert getattr(report.units, name) is None
    assert report.methodology is not None
    assert report.methodology.disclaimer


def test_calc_service_exports() -> None:
    """Модуль экспортирует ровно расчёт и сохраняющую обёртку."""
    assert set(calc_service.__all__) == {"calculate", "calculate_and_save"}

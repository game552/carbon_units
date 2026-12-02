"""Тесты среза S3: таблица базовой линии, годовой ряд и параметры методики.

Проверяем целостность baseline.csv относительно формул, поведение `series`
на границах покрытия, корректную ошибку при разрыве годов и синхронность
parameters.csv с `Params` из scripts/carbon_units.py.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from app.core.baseline import BaselineError, load_baseline_table, series, verify_table
from app.core.params import check_sync, load_params
from scripts.carbon_units import (
    BaselineTable,
    Params,
    Part,
    Row,
    baseline_emissions,
    c_base,
    c_from_biomass,
    calc_units,
    run_case,
    trend,
)


@pytest.mark.requires_data
def test_verify_table_clean(baseline_path) -> None:
    """baseline.csv согласован с формулами: расхождений нет."""
    table = load_baseline_table(str(baseline_path))
    assert verify_table(table) == []


@pytest.mark.requires_data
def test_series_covers_reference_horizon(baseline_path) -> None:
    """Годовой ряд RU_TVER_01/AGB покрывает 2019–2029 и упорядочен по годам."""
    table = load_baseline_table(str(baseline_path))
    row = series(table, "RU_TVER_01", "AGB", 2019, 2029)

    assert list(row) == list(range(2019, 2030))
    assert row[2019] == pytest.approx(table.stock("RU_TVER_01", "AGB", 2019))
    assert row[2029] == pytest.approx(table.stock("RU_TVER_01", "AGB", 2029))


@pytest.mark.requires_data
def test_series_bounds_validated(baseline_path) -> None:
    """Неверные границы ряда и выход за покрытие — BaselineError."""
    table = load_baseline_table(str(baseline_path))
    with pytest.raises(BaselineError):
        series(table, "RU_TVER_01", "AGB", 2029, 2019)
    with pytest.raises(BaselineError):
        series(table, "RU_TVER_01", "AGB", 2018, 2029)
    with pytest.raises(BaselineError):
        series(table, "RU_TVER_01", "AGB", 2019, 2030)


@pytest.mark.requires_data
def test_stock_at_year_end_boundary(baseline_path) -> None:
    """Запас на конечный год покрытия берётся из stock_end последней строки."""
    table = load_baseline_table(str(baseline_path))
    rows = table.rows("RU_TVER_01", "AGB")
    assert table.stock("RU_TVER_01", "AGB", 2029) == pytest.approx(rows[-1].stock_end)


def test_stock_gap_raises_baseline_error() -> None:
    """Разрыв годов внутри покрытия даёт BaselineError, а не UnboundLocalError."""
    table = BaselineTable(2015, 2019)
    table.add("A", "AGB", Row(2019, 2021, 10.0, 11.0, 0.5, 10.0, 12.0))
    table.add("A", "AGB", Row(2023, 2024, 13.0, 14.0, 1.0, 10.0, 12.0))

    # Год 2022 внутри покрытия (2019–2024), но не покрыт ни одной строкой.
    with pytest.raises(BaselineError):
        table.stock("A", "AGB", 2022)

    # Вне покрытия — по-прежнему BaselineError.
    with pytest.raises(BaselineError):
        table.stock("A", "AGB", 2025)


@pytest.mark.requires_data
def test_params_sync_with_code(params_path) -> None:
    """parameters.csv читается и совпадает с Params из scripts/carbon_units.py."""
    params = load_params(str(params_path))

    assert params.c_to_co2 == pytest.approx(44 / 12)
    assert params.unc_threshold == pytest.approx(0.10)
    assert params.buffer_share == pytest.approx(0.15)
    assert params.cf_agb == pytest.approx(0.47)
    assert params.unc_stop_ratio == pytest.approx(1.0)
    assert params.lk == pytest.approx(0.0)
    assert check_sync(params) == []
    # Без аргумента check_sync читает parameters.csv по умолчанию.
    assert check_sync() == []


@pytest.mark.requires_data
def test_check_sync_detects_new_field_mismatch(params_path) -> None:
    """Расхождение CF_AGB/UNC_stop_ratio/LK между CSV и кодом ловится check_sync."""
    params = load_params(str(params_path))
    diverged = replace(params, cf_agb=0.5, unc_stop_ratio=2.0, lk=1.0)

    issues = check_sync(diverged)

    assert any(issue.startswith("cf_agb:") for issue in issues)
    assert any(issue.startswith("unc_stop_ratio:") for issue in issues)
    assert any(issue.startswith("lk:") for issue in issues)


@pytest.mark.requires_data
def test_baseline_emissions_matches_formula(baseline_path) -> None:
    """E_base по таблице совпадает с расчётом по формулам g/c_base для всех AOI."""
    table = load_baseline_table(str(baseline_path))
    aois = sorted({aoi for aoi, _pool in table.keys()})
    params = Params()

    for aoi_id in aois:
        part = Part(aoi_id=aoi_id, area_ha=40.0, y_start=2023, y_end=2026)
        row = table.rows(aoi_id, "AGB")[0]
        g = trend(
            row.hist_start_mean, row.hist_end_mean, table.hist_start, table.hist_end
        )
        delta = c_base(
            row.hist_end_mean, g, part.y_end, table.hist_end
        ) - c_base(row.hist_end_mean, g, part.y_start, table.hist_end)
        expected = -part.area_ha * delta * params.c_to_co2
        assert baseline_emissions([part], table) == pytest.approx(expected, abs=0.01)


@pytest.mark.requires_data
def test_baseline_emissions_reference_value(baseline_path) -> None:
    """Числовой эталон E_base для RU_TVER_01 на окне 2023–2026."""
    table = load_baseline_table(str(baseline_path))
    parts = [Part(aoi_id="RU_TVER_01", area_ha=40.0, y_start=2023, y_end=2026)]

    assert baseline_emissions(parts, table) == pytest.approx(-151.2499, abs=0.01)


def test_c_from_biomass_uses_cf_parameter() -> None:
    """c_from_biomass: доля углерода задаётся параметром cf (по умолчанию 0.47)."""
    assert c_from_biomass(100.0) == pytest.approx(47.0)
    assert c_from_biomass(100.0, cf=0.5) == pytest.approx(50.0)
    assert Params().cf_agb == pytest.approx(0.47)


def test_unc_stop_ratio_stops_units() -> None:
    """Порог остановки H/R берётся из Params.unc_stop_ratio, а не из литерала 1."""
    # R = 200 - 100 = 100, H = max(100 - 40, 160 - 100) = 60, H/R = 0.6.
    kwargs = dict(E_base=200.0, E_proj=100.0, LK=0.0, L=40.0, U=160.0)

    # По умолчанию порог 1.0 — единицы считаются.
    assert calc_units(1.0, 1.0, **kwargs).Q > 0

    # Порог 0.5 — 0.6 ≥ 0.5, число единиц равно нулю.
    stopped = calc_units(1.0, 1.0, p=Params(unc_stop_ratio=0.5), **kwargs)
    assert stopped.Q == 0


def test_run_case_lk_defaults_to_params() -> None:
    """Если LK не задан в кейсе, берётся Params.lk из блока params."""
    case = {
        "parts": [],
        "A": 1.0,
        "dt": 1.0,
        "E_base": 200.0,
        "E_proj": 100.0,
        "L": 40.0,
        "U": 160.0,
        "params": {"lk": 10.0},
    }

    assert run_case(case).R == pytest.approx(90.0)

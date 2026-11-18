"""Контрольный (reference) пример среза S3.

Участок 100 га, биомасса 100 -> 104 т сухого вещества/га.
Проверяем чистые хелперы пересчёта биомассы в углерод и углерода в CO2-экв.,
а также воспроизводимость числа единиц Q = 395 через `calc_units`.

Допущение reference-сценария: L/U в репозитории не заданы, поэтому для
H/R = 0.20 (unc_threshold = 0.10) берём
    L = E_proj - 0.2 * R,  U = E_proj + 0.2 * R.
Это допущение теста, а не данные методики (см. open question в отчёте).
"""

from __future__ import annotations

import pytest

from app.core.baseline import c_from_biomass, e_from_delta_c
from scripts.carbon_units import calc_units, e_per_ha_per_year

AREA_HA = 100.0
DT = 3
E_BASE = -172.333  # из постановки reference-примера


def test_c_from_biomass() -> None:
    """t C/га = биомасса, т/га * 0.47."""
    assert c_from_biomass(100.0) == pytest.approx(47.0)
    assert c_from_biomass(104.0) == pytest.approx(48.88)


def test_projected_emissions_from_biomass_delta() -> None:
    """E_proj = -(c1 - c0) * A * 44/12 ≈ -689.333 т CO2-экв."""
    delta_c = c_from_biomass(104.0) - c_from_biomass(100.0)
    e_proj = e_from_delta_c(delta_c, AREA_HA)
    assert abs(e_proj - (-689.333)) <= 0.01


def test_reference_result_and_units() -> None:
    """R = E_base - E_proj ≈ 517; при H/R = 0.2 число единиц Q = 395."""
    delta_c = c_from_biomass(104.0) - c_from_biomass(100.0)
    e_proj = e_from_delta_c(delta_c, AREA_HA)

    r = E_BASE - e_proj - 0.0
    assert abs(r - 517.0) <= 0.01

    l = e_proj - 0.2 * r
    u = e_proj + 0.2 * r
    result = calc_units(AREA_HA, DT, E_BASE, e_proj, 0.0, l, u)

    assert result.R == pytest.approx(r)
    assert result.HR == pytest.approx(0.20)
    assert result.UNC == pytest.approx(0.10)
    assert result.Q == 395


def test_emissions_per_ha_per_year() -> None:
    """Удельные выбросы делятся на площадь и длительность периода."""
    e_proj = e_from_delta_c(c_from_biomass(104.0) - c_from_biomass(100.0), AREA_HA)
    assert e_per_ha_per_year(e_proj, AREA_HA, DT) == pytest.approx(e_proj / (AREA_HA * DT))

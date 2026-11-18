"""Тесты среза S7: сценарная неопределённость E и анализ чувствительности.

Синтетические растры (tmp_path) дают точно известные пиксельные SD, поэтому
ширина диапазона проверяется по прямой формуле. Реальные данные используются
только для калибровки с ``CCI_Change_2019_2020.tif`` и обзора четырёх AOI.
Модель не подгоняется под калибровочный продукт: при ``ρ = 0`` она должна
воспроизводить его SD в пределах допуска, при ``ρ > 0`` — закономерно уже.
"""

from __future__ import annotations

import csv
import json
import math
from pathlib import Path

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin
from shapely.geometry import box

from app.api.schemas.report import UncertaintyInfo
from app.core.baseline import load_baseline_table
from app.core.geometry import load_polygon, pixel_areas_ha
from app.core.report import build_uncertainty_info
from app.core.stock import read_cci_year
from app.core.uncertainty import (
    UncertaintyError,
    sensitivity_analysis,
    uncertainty_range,
)
from scripts.carbon_units import (
    Part,
    baseline_emissions,
    c_from_biomass,
    calc_units,
    e_from_delta_c,
    verify_table,
)

# Параметры методики.
CF = 0.47
CO2_PER_C = 44 / 12

# Сетка синтетических растров 3×4 (шаг 0.001°).
SYNTH_TRANSFORM = from_origin(32.9, 56.63, 0.001, 0.001)

# Полигон на две верхние левые ячейки и полигон на весь растр.
PAIR_POLYGON = box(32.9, 56.629, 32.902, 56.63)
FULL_POLYGON = box(32.9, 56.627, 32.904, 56.63)

AOI_IDS = ("RU_TVER_01", "RU_VOLOGDA_02", "RU_MORDOVIA_03", "RU_MORDOVIA_04")


def _write_cci(
    path: Path,
    agb: np.ndarray,
    sd: np.ndarray,
    *,
    transform=SYNTH_TRANSFORM,
    dtype: str = "uint16",
    nodata: float | None = None,
) -> Path:
    """Пишет двухканальный GeoTIFF CCI: канал 1 — AGB, канал 2 — SD."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=agb.shape[0],
        width=agb.shape[1],
        count=2,
        dtype=dtype,
        crs="EPSG:4326",
        transform=transform,
        nodata=nodata,
    ) as dst:
        dst.write(agb.astype(dtype), 1)
        dst.write(sd.astype(dtype), 2)
    return path


@pytest.fixture
def pair_dir(tmp_path: Path) -> Path:
    """Два года CCI: AGB растёт на 10 т/га, SD постоянна (20 т/га)."""
    agb_2019 = np.array(
        [
            [100, 300, 1000, 1000],
            [100, 100, 1000, 1000],
            [100, 100, 1000, 1000],
        ],
        dtype="uint16",
    )
    sd = np.full_like(agb_2019, 20)
    _write_cci(tmp_path / "SYNTH" / "CCI_Biomass_2019.tif", agb_2019, sd)
    _write_cci(tmp_path / "SYNTH" / "CCI_Biomass_2020.tif", agb_2019 + 10, sd)
    return tmp_path


def _write_baseline(path: Path, aoi_id: str = "SYNTH") -> Path:
    """Минимальная baseline.csv: g = 0.5 т C/га/год, покрытие 2019–2029."""
    path.parent.mkdir(parents=True, exist_ok=True)
    header = [
        "aoi_id",
        "pool",
        "year_start",
        "year_end",
        "baseline_stock_start_tc_ha",
        "baseline_stock_end_tc_ha",
        "historical_rate_tc_ha_yr",
        "reference_mean_2015_tc_ha",
        "reference_mean_2019_tc_ha",
    ]
    g = 0.5
    mean_2015, mean_2019 = 45.0, 47.0
    rows = []
    for year in range(2019, 2029):
        start = mean_2019 + g * (year - 2019)
        end = start + g
        rows.append([aoi_id, "AGB", year, year + 1, start, end, g, mean_2015, mean_2019])
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)
    return path


@pytest.fixture
def sensitivity_dir(tmp_path: Path) -> tuple[Path, Path]:
    """CCI 2019–2024 с линейным ростом AGB и baseline.csv со своим g."""
    for year in range(2019, 2025):
        agb = np.full((3, 4), 100 + 10 * (year - 2019), dtype="uint16")
        sd = np.full((3, 4), 10, dtype="uint16")
        _write_cci(tmp_path / "SYNTH" / f"CCI_Biomass_{year}.tif", agb, sd)
    baseline = _write_baseline(tmp_path / "methodology" / "baseline.csv")
    return tmp_path, baseline


# ----------------------- Неопределённость: синтетика -----------------------


def test_uncertainty_matches_pixel_formula(pair_dir: Path) -> None:
    """mid и sd_e совпадают с прямой пиксельной формулой при ρ = 0."""
    result = uncertainty_range(
        "SYNTH",
        2019,
        2020,
        rho=0.0,
        k=2.0,
        polygon=PAIR_POLYGON,
        data_dir=pair_dir,
    )

    areas = pixel_areas_ha(SYNTH_TRANSFORM, (3, 4), PAIR_POLYGON)[:1, :2]
    area = float(areas.sum())
    expected_mid = -10.0 * CF * area * CO2_PER_C
    sd_c = 20.0 * CF
    sd_diff = sd_c * math.sqrt(2.0)
    expected_sd_e = float(np.sqrt(((areas * sd_diff) ** 2).sum())) * CO2_PER_C

    assert result["mid"] == pytest.approx(expected_mid)
    assert result["sd_e"] == pytest.approx(expected_sd_e)
    assert result["lower"] == pytest.approx(expected_mid - 2 * expected_sd_e)
    assert result["upper"] == pytest.approx(expected_mid + 2 * expected_sd_e)


def test_width_is_monotonic_in_rho(pair_dir: Path) -> None:
    """ρ = 1 даёт нулевую ширину, ρ = 0 — самую широкую; ширина падает по ρ."""
    widths = {}
    for rho in (0.0, 0.5, 1.0):
        result = uncertainty_range(
            "SYNTH",
            2019,
            2020,
            rho=rho,
            polygon=PAIR_POLYGON,
            data_dir=pair_dir,
        )
        widths[rho] = result["upper"] - result["lower"]

    assert widths[0.0] > widths[0.5] > widths[1.0]
    assert widths[1.0] == pytest.approx(0.0, abs=1e-9)


def test_nodata_and_nan_pixels_are_skipped(tmp_path: Path) -> None:
    """NoData внутри полигона и NaN вне его не ломают суммы: расчёт конечен."""
    agb_start = np.full((3, 4), 100.0, dtype="float32")
    agb_start[0, 0] = -9999.0  # NoData (по тегу) внутри полигона
    agb_start[2, 3] = np.nan  # NaN вне полигона
    agb_end = np.full((3, 4), 110.0, dtype="float32")
    agb_end[2, 3] = np.nan
    sd = np.full((3, 4), 20.0, dtype="float32")
    sd[1, 1] = -9999.0  # NoData SD вне полигона
    sd[2, 3] = np.nan

    _write_cci(
        tmp_path / "SYNTH" / "CCI_Biomass_2019.tif",
        agb_start,
        sd,
        dtype="float32",
        nodata=-9999.0,
    )
    _write_cci(
        tmp_path / "SYNTH" / "CCI_Biomass_2020.tif",
        agb_end,
        sd,
        dtype="float32",
        nodata=-9999.0,
    )

    result = uncertainty_range(
        "SYNTH", 2019, 2020, polygon=PAIR_POLYGON, data_dir=tmp_path
    )

    # Единственный валидный пиксель полигона — [0, 1].
    area = float(pixel_areas_ha(SYNTH_TRANSFORM, (3, 4), PAIR_POLYGON)[0, 1])
    expected_mid = -10.0 * CF * area * CO2_PER_C
    sd_diff = 20.0 * CF * math.sqrt(2.0)
    expected_sd_e = area * sd_diff * CO2_PER_C

    assert all(
        math.isfinite(result[key]) for key in ("lower", "mid", "upper", "sd_e")
    )
    assert result["mid"] == pytest.approx(expected_mid)
    assert result["sd_e"] == pytest.approx(expected_sd_e)


def test_mid_ignores_missing_sd_but_stock_does_not(tmp_path: Path) -> None:
    """NaN SD при валидном AGB: mid совпадает со stock, sd_e конечен."""
    agb_start = np.array(
        [
            [100, 300, 1000, 1000],
            [100, 100, 1000, 1000],
            [100, 100, 1000, 1000],
        ],
        dtype="float32",
    )
    agb_end = agb_start + 10
    sd_start = np.full_like(agb_start, 20.0)
    sd_end = np.full_like(agb_start, 20.0)
    # SD отсутствует у одного из двух пикселей внутри полигона: AGB валиден.
    sd_start[0, 0] = np.nan
    sd_end[0, 0] = np.nan

    _write_cci(
        tmp_path / "SYNTH" / "CCI_Biomass_2019.tif",
        agb_start,
        sd_start,
        dtype="float32",
    )
    _write_cci(
        tmp_path / "SYNTH" / "CCI_Biomass_2020.tif",
        agb_end,
        sd_end,
        dtype="float32",
    )

    result = uncertainty_range(
        "SYNTH", 2019, 2020, polygon=PAIR_POLYGON, data_dir=tmp_path
    )

    # mid — те же E, что даёт запас в app.core.stock (маска «AGB обоих лет»).
    first = read_cci_year("SYNTH", 2019, polygon=PAIR_POLYGON, data_dir=tmp_path)
    last = read_cci_year("SYNTH", 2020, polygon=PAIR_POLYGON, data_dir=tmp_path)
    stock_mid = -(last.total_tc - first.total_tc) * CO2_PER_C

    # sd_e — только по пикселю с валидным SD ([0, 1]), а не по обоим.
    areas = pixel_areas_ha(SYNTH_TRANSFORM, (3, 4), PAIR_POLYGON)[0, :2]
    expected_sd_e = float(areas[1] * 20.0 * CF * math.sqrt(2.0)) * CO2_PER_C

    assert math.isfinite(result["sd_e"])
    assert result["mid"] == pytest.approx(stock_mid)
    assert result["sd_e"] == pytest.approx(expected_sd_e)
    assert result["lower"] <= result["mid"] <= result["upper"]


def test_zero_values_are_valid_pixels(tmp_path: Path) -> None:
    """Нулевая AGB — валидное значение: пиксель входит в площадь и в SD(E)."""
    agb_start = np.array(
        [
            [0, 100, 1000, 1000],
            [100, 100, 1000, 1000],
            [100, 100, 1000, 1000],
        ],
        dtype="uint16",
    )
    agb_end = agb_start.copy()
    agb_end[0, 1] += 10
    sd = np.full_like(agb_start, 20)

    _write_cci(tmp_path / "SYNTH" / "CCI_Biomass_2019.tif", agb_start, sd)
    _write_cci(tmp_path / "SYNTH" / "CCI_Biomass_2020.tif", agb_end, sd)

    result = uncertainty_range(
        "SYNTH", 2019, 2020, polygon=PAIR_POLYGON, data_dir=tmp_path
    )

    areas = pixel_areas_ha(SYNTH_TRANSFORM, (3, 4), PAIR_POLYGON)[0, :2]
    expected_mid = -10.0 * CF * float(areas[1]) * CO2_PER_C
    sd_diff = 20.0 * CF * math.sqrt(2.0)
    expected_sd_e = float(np.sqrt(((areas * sd_diff) ** 2).sum())) * CO2_PER_C

    assert all(
        math.isfinite(result[key]) for key in ("lower", "mid", "upper", "sd_e")
    )
    assert result["mid"] == pytest.approx(expected_mid)
    assert result["sd_e"] == pytest.approx(expected_sd_e)


def test_missing_sd_band_raises(tmp_path: Path) -> None:
    """Растр без канала SD — явная ошибка, а не «нулевая неопределённость»."""
    target = tmp_path / "SYNTH"
    target.mkdir(parents=True, exist_ok=True)
    for year in (2019, 2020):
        with rasterio.open(
            target / f"CCI_Biomass_{year}.tif",
            "w",
            driver="GTiff",
            height=3,
            width=4,
            count=1,
            dtype="uint16",
            crs="EPSG:4326",
            transform=SYNTH_TRANSFORM,
        ) as dst:
            dst.write(np.full((3, 4), 100, dtype="uint16"), 1)

    with pytest.raises(UncertaintyError, match="нет канала SD"):
        uncertainty_range(
            "SYNTH", 2019, 2020, polygon=PAIR_POLYGON, data_dir=tmp_path
        )


def test_range_order_finiteness_and_scenario_flags(pair_dir: Path) -> None:
    """lower <= mid <= upper, значения конечны, признаки сценарности на месте."""
    result = uncertainty_range(
        "SYNTH", 2019, 2020, polygon=PAIR_POLYGON, data_dir=pair_dir
    )

    assert all(
        math.isfinite(result[key]) for key in ("lower", "mid", "upper", "sd_e")
    )
    assert result["lower"] <= result["mid"] <= result["upper"]
    assert result["label"] == "сценарный"
    assert result["is_scenario"] is True
    assert result["unit"] == "т CO2-экв."
    assert 0.0 <= result["rho"] <= 1.0

    info = build_uncertainty_info(result)
    assert isinstance(info, UncertaintyInfo)
    assert info.lower == result["lower"]
    assert info.upper == result["upper"]
    assert info.label == "сценарный"
    assert info.is_scenario is True


# --------------------- Контроль основного расчёта (S3) ---------------------


def test_reference_units_unchanged() -> None:
    """E_proj=-689.333, E_base=-172.333, L/U по H/R=0.2 → Q = 395."""
    area, dt = 100.0, 3
    e_base = -172.333
    delta_c = c_from_biomass(104.0) - c_from_biomass(100.0)
    e_proj = e_from_delta_c(delta_c, area)

    r = e_base - e_proj
    lower = e_proj - 0.2 * r
    upper = e_proj + 0.2 * r
    result = calc_units(area, dt, e_base, e_proj, 0.0, lower, upper)

    assert result.R == pytest.approx(517.0)
    assert result.Q == 395


# ----------------------- Чувствительность: синтетика -----------------------


def test_sensitivity_uses_observed_trend(
    sensitivity_dir: tuple[Path, Path]
) -> None:
    """g_obs по CCI, e_base_alt сценарный, основной baseline.csv не изменён."""
    data_dir, baseline_path = sensitivity_dir
    area = read_cci_year(
        "SYNTH", 2024, polygon=FULL_POLYGON, data_dir=data_dir
    ).area_ha

    result = sensitivity_analysis(
        "SYNTH",
        polygon=FULL_POLYGON,
        data_dir=data_dir,
        baseline_path=baseline_path,
        area_ha=area,
    )

    # AGB 100 → 150 за 5 лет в углероде: g_obs = 50·0.47/5 = 4.7 т C/га/год.
    assert result["g_obs"] == pytest.approx(4.7)
    assert result["g_baseline"] == pytest.approx(0.5)
    assert result["label"] == "сценарный"
    assert result["is_scenario"] is True
    assert "исследовательск" in result["note"]

    # Основной расчёт совпадает с baseline.csv (и таблица сама согласована).
    table = load_baseline_table(str(baseline_path))
    assert verify_table(table) == []
    main = baseline_emissions([Part("SYNTH", area, 2019, 2029)], table)
    assert result["e_base_main"] == pytest.approx(main)

    # Альтернатива: якорь 47 т C/га + 4.7·10 лет → ΔC = 47 т C/га.
    assert result["e_base_alt"] == pytest.approx(-47.0 * area * CO2_PER_C)
    assert result["delta"] == pytest.approx(
        result["e_base_alt"] - result["e_base_main"]
    )


# -------------------------- Реальные данные CCI --------------------------


@pytest.fixture(scope="module")
def aoi_polygons(data_dir: Path) -> dict[str, object]:
    """Геометрии AOI из areas.geojson (EPSG:4326)."""
    raw = json.loads((data_dir / "areas.geojson").read_text(encoding="utf-8"))
    return {
        feature["properties"]["aoi_id"]: load_polygon(feature)
        for feature in raw["features"]
    }


@pytest.mark.requires_data
@pytest.mark.parametrize("aoi_id", AOI_IDS)
def test_reference_change_product_matches_model(
    aoi_id: str, data_dir: Path, aoi_polygons: dict[str, object]
) -> None:
    """Калибровка: модель при ρ = 0 воспроизводит SD продукта 2019–2020.

    ``CCI_Change_2019_2020.tif`` содержит готовую SD разности AGB, посчитанную
    как независимая комбинация годовых SD. Поэтому при ρ = 0 модельное SD(E)
    должно совпасть, а при ρ > 0 — быть меньше. Под продукт модель не
    подгоняется: ρ = 0 — консервативное допущение, зафиксированное в модуле.
    """
    polygon = aoi_polygons[aoi_id]
    model = uncertainty_range(
        aoi_id, 2019, 2020, rho=0.0, polygon=polygon, data_dir=data_dir
    )

    change_path = data_dir / aoi_id / "CCI_Change_2019_2020.tif"
    with rasterio.open(change_path) as src:
        difference = src.read(1).astype(float)
        difference_sd = src.read(2).astype(float)
        areas = pixel_areas_ha(
            src.transform, src.shape, polygon, raster_crs=src.crs
        )
    valid = np.isfinite(difference) & np.isfinite(difference_sd)
    weights = np.where(valid, areas, 0.0)
    reference_mid = -float((weights * difference).sum()) * CF * CO2_PER_C
    reference_sd_e = (
        float(np.sqrt(((weights * difference_sd) ** 2).sum())) * CF * CO2_PER_C
    )

    assert model["mid"] == pytest.approx(reference_mid, rel=1e-6)
    assert model["sd_e"] == pytest.approx(reference_sd_e, rel=0.01)

    # При положительной корреляции ширина только уменьшается.
    correlated = uncertainty_range(
        aoi_id, 2019, 2020, rho=0.5, polygon=polygon, data_dir=data_dir
    )
    assert correlated["sd_e"] <= model["sd_e"]


@pytest.mark.requires_data
@pytest.mark.parametrize("aoi_id", AOI_IDS)
def test_all_aoi_range_is_finite(
    aoi_id: str, data_dir: Path, aoi_polygons: dict[str, object]
) -> None:
    """Все 4 AOI: диапазон конечен, упорядочен и U − L >= 0."""
    result = uncertainty_range(
        aoi_id, 2019, 2024, polygon=aoi_polygons[aoi_id], data_dir=data_dir
    )

    assert result["lower"] <= result["mid"] <= result["upper"]
    assert result["upper"] - result["lower"] >= 0.0
    assert all(
        math.isfinite(result[key]) for key in ("lower", "mid", "upper", "sd_e")
    )

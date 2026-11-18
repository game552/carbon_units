"""Тесты среза S5: наблюдаемый запас и изменение по CCI Biomass.

Проверяем площадное взвешивание, конверсию биомассы в углерод (cf=0.47),
формулы изменения запаса и выбросов, годовой ряд 2019–2024, крайние случаи
и отсутствие двойной конверсии для уже углеродных значений baseline.csv.

Растры для большинства тестов синтетические (tmp_path), чтобы ожидаемые
значения были известны точно; реальные данные используются только там, где
важна интеграция с CCI.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin
from shapely.geometry import Point, box

from app.api.schemas.report import StockInfo, YearlySeries
from app.core.baseline import load_baseline_table
from app.core.geometry import load_polygon, pixel_areas_ha
from app.core.report import build_stock_info, build_yearly_series
from app.core.stock import (
    StockError,
    cci_path,
    read_cci_year,
    stock_change,
    stock_series,
)

# Параметры методики: доля углерода в сухой биомассе и молярное отношение.
CF = 0.47
CO2_PER_C = 44 / 12

# AOI из app/data/areas.geojson (все четыре участка).
AOI_IDS = ("RU_TVER_01", "RU_VOLOGDA_02", "RU_MORDOVIA_03", "RU_MORDOVIA_04")

# Шаг растра 0.001° по широте/долготе и его левый верхний угол.
_SYNTH_TRANSFORM = from_origin(32.9, 56.63, 0.001, 0.001)


def _write_cci(
    path: Path,
    agb: np.ndarray,
    sd: np.ndarray | None = None,
    *,
    transform=_SYNTH_TRANSFORM,
    nodata: int | None = None,
) -> Path:
    """Пишет двухканальный GeoTIFF CCI: канал 1 — AGB, канал 2 — SD."""
    if sd is None:
        sd = np.full_like(agb, 0)
    path.parent.mkdir(parents=True, exist_ok=True)
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=agb.shape[0],
        width=agb.shape[1],
        count=2,
        dtype="uint16",
        crs="EPSG:4326",
        transform=transform,
        nodata=nodata,
    ) as dst:
        dst.write(agb.astype("uint16"), 1)
        dst.write(sd.astype("uint16"), 2)
    return path


@pytest.fixture
def synthetic_data_dir(tmp_path: Path) -> Path:
    """Синтетический AOI: 3×4 пикселя с разными AGB и постоянным SD=20."""
    agb = np.array(
        [
            [100, 300, 1000, 1000],
            [100, 100, 1000, 1000],
            [100, 100, 1000, 1000],
        ],
        dtype="uint16",
    )
    sd = np.full_like(agb, 20)
    _write_cci(tmp_path / "SYNTH" / "CCI_Biomass_2024.tif", agb, sd)
    return tmp_path


@pytest.fixture(scope="module")
def aoi_polygons(data_dir: Path) -> dict[str, object]:
    """Геометрии AOI из areas.geojson (EPSG:4326)."""
    raw = json.loads((data_dir / "areas.geojson").read_text(encoding="utf-8"))
    return {
        feature["properties"]["aoi_id"]: load_polygon(feature)
        for feature in raw["features"]
    }


def _area_ha_from_csv(data_dir: Path, aoi_id: str) -> float:
    """Площадь AOI из areas.csv (эталон для сравнения с растровым взвешиванием)."""
    import csv

    with (data_dir / "areas.csv").open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            if row["aoi_id"] == aoi_id:
                return float(row["area_ha"])
    raise KeyError(aoi_id)


# ---------------------- Синтетика: взвешивание и формулы ----------------------


def test_weighting_and_carbon_conversion(synthetic_data_dir: Path) -> None:
    """C = Σ aᵢ·bᵢ·cf, A = Σ aᵢ, запас на гектар — отношение C/A.

    Полигон покрывает два левых пикселя верхней строки (AGB 100 и 300);
    площади пикселей в одной строке равны, поэтому средний AGB — 200.
    """
    polygon = box(32.9, 56.629, 32.902, 56.63)
    agb = np.array([[100, 300], [0, 0]], dtype=float)
    # Независимый расчёт площадей тем же геометрическим инструментом.
    areas = pixel_areas_ha(_SYNTH_TRANSFORM, (3, 4), polygon)[:1, :2]
    expected_area = float(areas.sum())
    expected_total = float((areas * agb * CF).sum())

    stock = read_cci_year(
        "SYNTH", 2024, polygon=polygon, data_dir=synthetic_data_dir
    )

    assert stock.year == 2024
    assert stock.area_ha == pytest.approx(expected_area)
    assert stock.total_tc == pytest.approx(expected_total)
    assert stock.carbon_tc_ha == pytest.approx(expected_total / expected_area)
    # Площади двух пикселей равны → средний AGB ровно 200.
    assert stock.agb_t_ha == pytest.approx(200.0)
    assert stock.carbon_tc_ha == pytest.approx(200.0 * CF)
    # Канал 2 возвращается вместе с запасом (SD=20 → 20·cf в углеродных).
    assert stock.sd_agb_t_ha == pytest.approx(20.0)
    assert stock.sd_carbon_tc_ha == pytest.approx(20.0 * CF)


def test_pixels_outside_polygon_are_ignored(synthetic_data_dir: Path) -> None:
    """Пиксели вне полигона не влияют на запас (внутри AGB=100, снаружи 1000)."""
    polygon = box(32.9, 56.629, 32.902, 56.63)
    stock = read_cci_year(
        "SYNTH", 2024, polygon=polygon, data_dir=synthetic_data_dir
    )
    assert stock.agb_t_ha == pytest.approx(200.0)
    assert stock.agb_t_ha < 1000.0


def test_zero_agb_is_valid_not_an_error(synthetic_data_dir: Path) -> None:
    """0 — допустимое значение AGB: не ошибка, а честный ноль в среднем."""
    polygon = box(32.9, 56.629, 32.902, 56.63)
    path = synthetic_data_dir / "SYNTH" / "CCI_Biomass_2020.tif"
    _write_cci(path, np.array([[0, 0, 1000, 1000], [0, 0, 1000, 1000], [0, 0, 1000, 1000]]))

    stock = read_cci_year(
        "SYNTH", 2020, polygon=polygon, data_dir=synthetic_data_dir
    )
    # Нулевые пиксели дают ровно нулевой запас (допуск — на float-шум площадей).
    assert stock.agb_t_ha == pytest.approx(0.0, abs=1e-9)
    assert stock.total_tc == pytest.approx(0.0, abs=1e-9)
    assert stock.carbon_tc_ha == pytest.approx(0.0, abs=1e-9)


def test_stock_change_formulas(tmp_path: Path) -> None:
    """ΔC = C(t1) − C(t0), E = −ΔC·44/12, e = E/(A·dt)."""
    polygon = box(32.9, 56.627, 32.904, 56.63)  # весь растр 3×4
    agb = np.full((3, 4), 100, dtype="uint16")
    _write_cci(tmp_path / "SYNTH" / "CCI_Biomass_2019.tif", agb)
    _write_cci(tmp_path / "SYNTH" / "CCI_Biomass_2024.tif", np.full((3, 4), 200, dtype="uint16"))

    stocks = stock_series(
        "SYNTH", [2019, 2024], polygon=polygon, data_dir=tmp_path
    )
    change = stock_change(stocks, 2019, 2024)

    area = stocks[0].area_ha
    expected_delta = (200 - 100) * CF * area
    expected_e = -expected_delta * CO2_PER_C

    assert change.dt == 5
    assert change.delta_c_tc == pytest.approx(expected_delta)
    assert change.emissions_t_co2e == pytest.approx(expected_e)
    assert change.e_per_ha_per_year == pytest.approx(expected_e / (area * 5))


def test_change_with_equal_years_raises(synthetic_data_dir: Path) -> None:
    """dt == 0 → понятная ошибка StockError, а не ZeroDivisionError."""
    polygon = box(32.9, 56.629, 32.902, 56.63)
    stocks = stock_series(
        "SYNTH", [2024], polygon=polygon, data_dir=synthetic_data_dir
    )
    with pytest.raises(StockError, match="dt"):
        stock_change(stocks, 2024, 2024)


def test_missing_year_raises(synthetic_data_dir: Path) -> None:
    """Отсутствующий файл года → StockError с понятным сообщением."""
    polygon = box(32.9, 56.629, 32.902, 56.63)
    with pytest.raises(StockError, match="2018"):
        read_cci_year(
            "SYNTH", 2018, polygon=polygon, data_dir=synthetic_data_dir
        )


def test_empty_intersection_raises(synthetic_data_dir: Path) -> None:
    """Полигон вне растра → StockError, а не тихий ноль."""
    far_away = box(0.0, 0.0, 0.001, 0.001)
    with pytest.raises(StockError, match="пересека"):
        read_cci_year(
            "SYNTH", 2024, polygon=far_away, data_dir=synthetic_data_dir
        )


def test_zero_area_raises(synthetic_data_dir: Path) -> None:
    """Нулевая площадь пересечения (точка) → StockError про A == 0."""
    with pytest.raises(StockError, match="площад"):
        read_cci_year(
            "SYNTH", 2024, polygon=Point(32.901, 56.629), data_dir=synthetic_data_dir
        )


def test_nodata_none_keeps_zero_pixels(tmp_path: Path) -> None:
    """Без тега NoData нули — валидные значения и участвуют в площади/среднем."""
    agb = np.zeros((3, 4), dtype="uint16")
    agb[:, 2:] = 1000
    _write_cci(tmp_path / "SYNTH" / "CCI_Biomass_2024.tif", agb)  # nodata=None
    polygon = box(32.9, 56.627, 32.904, 56.63)  # весь растр

    stock = read_cci_year("SYNTH", 2024, polygon=polygon, data_dir=tmp_path)
    expected_area = float(
        pixel_areas_ha(_SYNTH_TRANSFORM, (3, 4), polygon).sum()
    )

    # Нулевые пиксели не отброшены: площадь — весь растр, половина нулей в среднем.
    assert stock.area_ha == pytest.approx(expected_area)
    assert stock.agb_t_ha == pytest.approx(500.0)


def test_nodata_tag_masks_only_nodata(tmp_path: Path) -> None:
    """Реальный NoData исключается, а ноль в той же сетке остаётся валидным."""
    agb = np.array(
        [
            [0, 500, 1000, 1000],
            [100, 65000, 1000, 1000],
            [100, 100, 1000, 1000],
        ],
        dtype="uint16",
    )
    _write_cci(
        tmp_path / "SYNTH" / "CCI_Biomass_2024.tif", agb, nodata=65000
    )
    polygon = box(32.9, 56.627, 32.904, 56.63)
    areas = pixel_areas_ha(_SYNTH_TRANSFORM, (3, 4), polygon)
    valid = agb != 65000

    stock = read_cci_year("SYNTH", 2024, polygon=polygon, data_dir=tmp_path)

    assert stock.area_ha == pytest.approx(float(areas[valid].sum()))
    assert stock.agb_t_ha == pytest.approx(
        float((areas[valid] * agb[valid]).sum() / areas[valid].sum())
    )


def test_cci_path_rejects_unsafe_aoi_id() -> None:
    """AOI с символами пути не подставляется в путь (StockError)."""
    with pytest.raises(StockError):
        cci_path("../evil", 2024)


# --------------------------- Реальные данные CCI ----------------------------


@pytest.mark.requires_data
def test_real_tver_current_stock(data_dir: Path) -> None:
    """RU_TVER_01, 2024: запас конечный и согласован со средним AGB·0.47."""
    stocks = stock_series("RU_TVER_01", range(2019, 2025), data_dir=data_dir)
    assert [s.year for s in stocks] == list(range(2019, 2025))

    current = stocks[-1]
    assert current.year == 2024
    assert np.isfinite(current.carbon_tc_ha)
    assert current.carbon_tc_ha > 0.0

    with rasterio.open(data_dir / "RU_TVER_01" / "CCI_Biomass_2024.tif") as src:
        mean_agb = float(src.read(1).astype(float).mean())
    # Площадное взвешивание близко к простому среднему на ровной сетке.
    assert current.carbon_tc_ha == pytest.approx(mean_agb * CF, rel=0.05)


@pytest.mark.requires_data
@pytest.mark.parametrize("aoi_id", AOI_IDS)
def test_all_aoi_current_stock_and_area(
    aoi_id: str, data_dir: Path, aoi_polygons: dict[str, object]
) -> None:
    """Все AOI: запас > 0, площадь взвешивания совпадает с areas.csv."""
    stock = read_cci_year(
        aoi_id, 2024, polygon=aoi_polygons[aoi_id], data_dir=data_dir
    )
    assert stock.carbon_tc_ha > 0.0
    assert stock.area_ha > 0.0
    assert stock.area_ha == pytest.approx(_area_ha_from_csv(data_dir, aoi_id), rel=1e-3)


@pytest.mark.requires_data
def test_baseline_stock_is_not_double_converted(data_dir: Path) -> None:
    """baseline_stock_* уже в углероде: cf=0.47 к нему повторно не применяется."""
    table = load_baseline_table(str(data_dir / "methodology" / "baseline.csv"))
    row = table.rows("RU_TVER_01", "AGB")[0]
    stock_2019 = read_cci_year("RU_TVER_01", 2019, data_dir=data_dir)

    # Запас 2019 из таблицы ≈ AGB·0.47 (углерод), а не сам AGB.
    assert row.stock_start == pytest.approx(stock_2019.carbon_tc_ha, rel=0.02)
    assert row.stock_start < 0.75 * stock_2019.agb_t_ha


# --------------------- Сборка полей контракта (report.py) --------------------


@pytest.fixture(scope="module")
def all_series(data_dir: Path) -> dict[str, list]:
    """Годовые ряды 2019–2024 по всем AOI (считаются один раз на модуль)."""
    return {
        aoi_id: stock_series(aoi_id, range(2019, 2025), data_dir=data_dir)
        for aoi_id in AOI_IDS
    }


@pytest.mark.requires_data
def test_build_stock_info_contract(all_series: dict[str, list]) -> None:
    """StockInfo: текущий год 2024, by_aoi по участкам, total_tc — сумма масс."""
    info = build_stock_info(all_series, year=2024)
    assert isinstance(info, StockInfo)
    assert info.year == 2024
    assert [item.aoi_id for item in info.by_aoi] == sorted(AOI_IDS)

    expected_total = sum(
        next(s for s in series if s.year == 2024).total_tc
        for series in all_series.values()
    )
    expected_area = sum(
        next(s for s in series if s.year == 2024).area_ha
        for series in all_series.values()
    )
    assert info.total_tc == pytest.approx(expected_total)
    assert info.current_tc_ha == pytest.approx(expected_total / expected_area)


@pytest.mark.requires_data
def test_build_yearly_series_keeps_cumulative_separate(
    all_series: dict[str, list]
) -> None:
    """YearlySeries: годовые точки 2019–2024, накопленное — отдельные поля."""
    yearly = build_yearly_series(all_series)
    assert isinstance(yearly, YearlySeries)
    assert [point.year for point in yearly.points] == list(range(2019, 2025))
    assert yearly.points[0].delta_tc_ha == 0.0
    assert yearly.points[0].emissions_t_co2e == 0.0

    first_total = sum(s[0].total_tc for s in all_series.values())
    last_total = sum(s[-1].total_tc for s in all_series.values())
    assert yearly.cumulative_emissions_t_co2e == pytest.approx(
        -(last_total - first_total) * CO2_PER_C
    )
    assert yearly.cumulative_delta_tc_ha == pytest.approx(
        yearly.points[-1].stock_tc_ha - yearly.points[0].stock_tc_ha
    )

"""Тесты базовой линии «на лету» (E2b-1): полигоны, синтетика, ошибки.

Часть тестов идёт по реальным данным ``app/data`` (маркер ``requires_data``):
сравниваем расчётные исторические средние и строки таблицы с
``methodology/baseline.csv``. Остальные тесты — на синтетических растрах
(``tmp_path``), без сети и без реальных данных.
"""

from __future__ import annotations

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin
from shapely.geometry import box

from app.core.baseline import load_baseline_table
from app.core.baseline_onthefly import (
    BaselineError,
    baseline_table_for_polygon,
    baseline_table_with_metadata,
    build_baseline_table,
    build_metadata,
    historical_means,
)
from app.core.params import MethodologyParams, load_params
from app.core.stock import StockError, load_aoi_polygon
from scripts.carbon_units import verify_table

# AOI из app/data/areas.geojson (все четыре участка).
AOI_IDS = ("RU_TVER_01", "RU_VOLOGDA_02", "RU_MORDOVIA_03", "RU_MORDOVIA_04")

# Площадно-взвешенные средние из CCI расходятся с baseline.csv не более чем на
# ~1.2e-4 относительно (разная реализация площадей пикселей, не округление CSV).
# Допуск 1e-3 оставляет запас и при этом ловит сломанную формулу.
REL_TOL = 1e-3
# У малого тренда (MORDOVIA_04, g≈0.044) относительная погрешность средних
# усиливается при делении на 4 года, поэтому скорость сверяем по модулю.
RATE_ABS_TOL = 1e-3

# ---------------------- Синтетика: параметры и растры ----------------------

CF = 0.47
# 4×4 пикселя 0.001° в EPSG:4326; квадрат покрывает растр целиком.
_TRANSFORM = from_origin(32.9, 56.63, 0.001, 0.001)
_POLYGON = box(32.9, 56.626, 32.904, 56.63)


def _params(
    *,
    cf: float = CF,
    hist_start: int = 2015,
    hist_end: int = 2019,
    scenario_end: int = 2029,
) -> MethodologyParams:
    """Параметры методики для синтетических тестов (без чтения CSV)."""
    return MethodologyParams(
        cf_agb=cf,
        c_to_co2=44 / 12,
        unc_threshold=0.10,
        unc_stop_ratio=1.0,
        buffer_share=0.15,
        lk=0.0,
        price_low=float("nan"),
        price_base=float("nan"),
        price_high=float("nan"),
        history_start_year=hist_start,
        history_end_year=hist_end,
        scenario_end_year=scenario_end,
    )


def _write_cci(path, agb: int) -> None:
    """Пишет постоянный двухканальный GeoTIFF CCI: AGB и AGB_SD."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = np.full((4, 4), agb, dtype="uint16")
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=4,
        width=4,
        count=2,
        dtype="uint16",
        crs="EPSG:4326",
        transform=_TRANSFORM,
    ) as dst:
        dst.write(data, 1)
        dst.write(np.zeros_like(data), 2)
        dst.set_band_description(1, "AGB")
        dst.set_band_description(2, "AGB_SD")


def _write_series(tmp_path, key: str, values: dict[int, int]) -> None:
    """Пишет по одному растру CCI на каждый год из ``values``."""
    for year, agb in values.items():
        _write_cci(tmp_path / key / f"CCI_Biomass_{year}.tif", agb)


# ---------------------- Реальные данные: сверка с baseline.csv ----------------------


@pytest.mark.requires_data
@pytest.mark.parametrize("aoi_id", AOI_IDS)
def test_historical_means_match_baseline_csv(data_dir, baseline_path, aoi_id):
    """``historical_means`` воспроизводит reference_mean_* из baseline.csv."""
    table = load_baseline_table(str(baseline_path))
    polygon = load_aoi_polygon(aoi_id, data_dir=data_dir)
    ref_start, ref_end = historical_means(
        data_dir,
        aoi_id,
        polygon,
        hist_start=table.hist_start,
        hist_end=table.hist_end,
        cf=CF,
    )
    row = table.rows(aoi_id, "AGB")[0]
    assert ref_start == pytest.approx(row.hist_start_mean, rel=REL_TOL)
    assert ref_end == pytest.approx(row.hist_end_mean, rel=REL_TOL)


@pytest.mark.requires_data
@pytest.mark.parametrize("aoi_id", AOI_IDS)
def test_baseline_table_for_polygon_matches_csv(
    data_dir, baseline_path, params_path, aoi_id
):
    """Таблица «на лету» повторяет строки baseline.csv в пределах допуска."""
    csv_table = load_baseline_table(str(baseline_path))
    params = load_params(str(params_path))
    polygon = load_aoi_polygon(aoi_id, data_dir=data_dir)

    table = baseline_table_for_polygon(data_dir, aoi_id, polygon, params)
    # Внутренняя согласованность: строки и скорости точно по формулам.
    assert verify_table(table) == []

    got = table.rows(aoi_id, "AGB")
    expected = csv_table.rows(aoi_id, "AGB")
    assert len(got) == len(expected)

    for row, ref in zip(got, expected):
        assert (row.year_start, row.year_end) == (ref.year_start, ref.year_end)
        assert row.stock_start == pytest.approx(ref.stock_start, rel=REL_TOL)
        assert row.stock_end == pytest.approx(ref.stock_end, rel=REL_TOL)
        assert row.rate == pytest.approx(ref.rate, abs=RATE_ABS_TOL)
        assert row.hist_start_mean == pytest.approx(ref.hist_start_mean, rel=REL_TOL)
        assert row.hist_end_mean == pytest.approx(ref.hist_end_mean, rel=REL_TOL)


@pytest.mark.requires_data
@pytest.mark.parametrize("aoi_id", AOI_IDS)
def test_formula_reproduces_csv_rows_exactly(baseline_path, params_path, aoi_id):
    """При reference_mean из CSV формула даёт строки baseline.csv (tol 1e-6)."""
    csv_table = load_baseline_table(str(baseline_path))
    params = load_params(str(params_path))
    row = csv_table.rows(aoi_id, "AGB")[0]

    table = build_baseline_table(
        aoi_id,
        row.hist_start_mean,
        row.hist_end_mean,
        hist_start=csv_table.hist_start,
        hist_end=csv_table.hist_end,
        scenario_end=params.scenario_end_year,
    )
    assert verify_table(table) == []

    got = table.rows(aoi_id, "AGB")
    expected = csv_table.rows(aoi_id, "AGB")
    assert len(got) == len(expected)
    for item, ref in zip(got, expected):
        assert item.year_start == ref.year_start
        assert item.year_end == ref.year_end
        assert item.stock_start == pytest.approx(ref.stock_start, abs=1e-6)
        assert item.stock_end == pytest.approx(ref.stock_end, abs=1e-6)
        assert item.rate == pytest.approx(ref.rate, abs=1e-6)


# ---------------------- Синтетика: логика формулы ----------------------


def test_growth_builds_rows_and_metadata(tmp_path):
    """Рост: g > 0, границы строк и метаданные соответствуют формуле."""
    key = "SYNTH"
    _write_series(tmp_path, key, {2015: 100, 2019: 200})

    ref_start, ref_end = historical_means(
        tmp_path, key, _POLYGON, hist_start=2015, hist_end=2019, cf=CF
    )
    assert ref_start == pytest.approx(100 * CF, rel=1e-9)
    assert ref_end == pytest.approx(200 * CF, rel=1e-9)

    table, meta = baseline_table_with_metadata(
        tmp_path, key, _POLYGON, _params(), scenario_end=2024
    )
    assert verify_table(table) == []

    g = (ref_end - ref_start) / 4
    assert meta.g == pytest.approx(g, rel=1e-12)
    assert meta.ref_start == pytest.approx(ref_start)
    assert meta.ref_end == pytest.approx(ref_end)
    assert meta.clipped_at_zero is False

    rows = table.rows(key, "AGB")
    assert len(rows) == 2024 - 2019
    assert rows[0].year_start == 2019
    assert rows[-1].year_end == 2024
    for prev, nxt in zip(rows, rows[1:]):
        assert nxt.year_start == prev.year_end
    for row in rows:
        assert row.rate == pytest.approx(g, rel=1e-12)
        assert row.stock_start == pytest.approx(ref_end + g * (row.year_start - 2019))
        assert row.stock_end == pytest.approx(ref_end + g * (row.year_end - 2019))
    assert rows[0].stock_start == pytest.approx(ref_end)
    assert rows[-1].stock_end == pytest.approx(ref_end + g * 5)


def test_decline_clips_at_zero(tmp_path):
    """Падение: c_base упирается в 0, clipped_at_zero=True, дальше нули."""
    key = "SYNTH"
    _write_series(tmp_path, key, {2015: 100, 2019: 20})

    table, meta = baseline_table_with_metadata(
        tmp_path, key, _POLYGON, _params(), scenario_end=2024
    )
    assert meta.g < 0
    assert meta.clipped_at_zero is True
    assert verify_table(table) == []

    rows = table.rows(key, "AGB")
    by_start = {row.year_start: row for row in rows}
    # ref_end = 20*CF = 9.4; g = (9.4 - 47) / 4 = -9.4 -> ноль уже в 2020.
    assert by_start[2019].stock_start == pytest.approx(20 * CF)
    assert by_start[2019].stock_end == pytest.approx(0.0)
    assert by_start[2020].stock_start == pytest.approx(0.0)
    for row in rows:
        assert row.stock_start >= 0.0
        assert row.stock_end >= 0.0


def test_constant_series_has_zero_trend(tmp_path):
    """Постоянство: g = 0, все запасы равны ref, клиппинг не срабатывает."""
    key = "SYNTH"
    _write_series(tmp_path, key, {2015: 100, 2019: 100})

    table, meta = baseline_table_with_metadata(
        tmp_path, key, _POLYGON, _params(), scenario_end=2024
    )
    assert meta.g == pytest.approx(0.0)
    assert meta.clipped_at_zero is False
    for row in table.rows(key, "AGB"):
        assert row.stock_start == pytest.approx(100 * CF, rel=1e-9)
        assert row.stock_end == pytest.approx(100 * CF, rel=1e-9)
        assert row.rate == pytest.approx(0.0)


def test_metadata_from_explicit_means_clip_flag():
    """``build_metadata`` ловит клиппинг и при явно заданных средних."""
    meta = build_metadata(
        "SYNTH", 47.0, 9.4, hist_start=2015, hist_end=2019, scenario_end=2024
    )
    assert meta.clipped_at_zero is True
    assert meta.g == pytest.approx((9.4 - 47.0) / 4)


# ---------------------- Синтетика: доменные ошибки ----------------------


def test_reject_non_increasing_history_years(tmp_path):
    """``hist_end <= hist_start`` — BaselineError, без чтения растров."""
    with pytest.raises(BaselineError):
        historical_means(
            tmp_path, "SYNTH", _POLYGON, hist_start=2019, hist_end=2015, cf=CF
        )


def test_reject_scenario_end_before_history_end():
    """``scenario_end < hist_end`` — BaselineError."""
    with pytest.raises(BaselineError):
        build_baseline_table(
            "SYNTH", 47.0, 94.0, hist_start=2015, hist_end=2019, scenario_end=2018
        )
    with pytest.raises(BaselineError):
        build_metadata(
            "SYNTH", 47.0, 94.0, hist_start=2015, hist_end=2019, scenario_end=2018
        )


def test_missing_raster_is_stock_error(tmp_path):
    """Отсутствующий файл исторического года — StockError."""
    key = "SYNTH"
    _write_series(tmp_path, key, {2015: 100})  # нет 2019
    with pytest.raises(StockError):
        historical_means(
            tmp_path, key, _POLYGON, hist_start=2015, hist_end=2019, cf=CF
        )


def test_zero_mean_is_baseline_error(tmp_path):
    """Нулевое историческое среднее — BaselineError (неположительный запас)."""
    key = "SYNTH"
    _write_series(tmp_path, key, {2015: 100, 2019: 0})
    with pytest.raises(BaselineError):
        historical_means(
            tmp_path, key, _POLYGON, hist_start=2015, hist_end=2019, cf=CF
        )

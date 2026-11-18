"""Тесты среза S8: анализ изменений GFC/MODIS/Sentinel-2.

Проверяем контрольные счётчики по предоставленным данным (Тверь, Вологда,
Мордовия), исключение облачной сцены Sentinel-2, применение маски SCL,
контракт GeoJSON-фич и крайние случаи без исключений наружу.
"""

from __future__ import annotations

import csv
import math
from datetime import date
from pathlib import Path

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin
from shapely.geometry import Polygon, box
from shapely.geometry.base import BaseGeometry

from app.api.schemas.report import (
    CauseStatus,
    ChangeFeature,
    ChangeProperties,
)
from app.core.changes import (
    BLOCKED_SCENE_DATES,
    GEOMETRY_AREA_TOLERANCE,
    MAX_GEOMETRY_PIXELS,
    SOURCE_OVERLAP_WARNING,
    _center_pixel_areas,
    _mask_geometry,
    _modis_qa_valid,
    _normalize_shares,
    gfc_loss,
    modis_burn,
    sentinel2_dnbr,
    changes_features,
)
from app.core.geometry import load_polygon, pixel_areas_ha, polygon_area_ha

AOIS = ("RU_TVER_01", "RU_VOLOGDA_02", "RU_MORDOVIA_03", "RU_MORDOVIA_04")


@pytest.fixture(scope="session")
def aoi_polygons(data_dir: Path) -> dict[str, BaseGeometry]:
    """Полигоны всех AOI из areas.geojson."""
    return {
        aoi_id: load_polygon(data_dir / "areas.geojson", feature_id=aoi_id)
        for aoi_id in AOIS
    }


@pytest.fixture(scope="session")
def gfc_vologda(aoi_polygons) -> object:
    """Потери GFC по Вологде (единожды на сессию)."""
    return gfc_loss(aoi_polygons["RU_VOLOGDA_02"], "RU_VOLOGDA_02")


@pytest.fixture(scope="session")
def modis_results(aoi_polygons) -> dict[str, object]:
    """Результаты MODIS по всем AOI (единожды на сессию)."""
    return {
        aoi_id: modis_burn(polygon, aoi_id)
        for aoi_id, polygon in aoi_polygons.items()
    }


@pytest.fixture(scope="session")
def sentinel_mordovia(aoi_polygons) -> object:
    """Пара летних сцен Sentinel-2 Мордовии-03 (2019 → 2022)."""
    return sentinel2_dnbr(
        "RU_MORDOVIA_03",
        2019,
        2022,
        polygon=aoi_polygons["RU_MORDOVIA_03"],
    )


@pytest.fixture(scope="session")
def features_mordovia(aoi_polygons) -> list[dict]:
    """GeoJSON-фичи изменений Мордовии-03."""
    return changes_features("RU_MORDOVIA_03", aoi_polygons["RU_MORDOVIA_03"])


@pytest.fixture(scope="session")
def features_mordovia_with_geometry(aoi_polygons) -> list[dict]:
    """Фичи Мордовии-03 с геометрией затронутых пикселей."""
    return changes_features(
        "RU_MORDOVIA_03",
        aoi_polygons["RU_MORDOVIA_03"],
        include_geometry=True,
    )


# --------------------------------------------------------------------------
# GFC
# --------------------------------------------------------------------------


@pytest.mark.requires_data
def test_gfc_tver_has_no_loss_2020_2024(aoi_polygons) -> None:
    """В Твери за 2020–2024 нет потерь: коды lossyear 20..24 отсутствуют."""
    result = gfc_loss(aoi_polygons["RU_TVER_01"], "RU_TVER_01")

    assert result.status == "ok"
    assert result.loss_pixels == 0
    assert result.loss_area_ha == 0.0
    assert sum(result.by_year_pixels.values()) == 0


@pytest.mark.requires_data
def test_gfc_vologda_has_exact_loss_count(gfc_vologda) -> None:
    """В Вологде ровно 7977 пикселей потерь за 2020–2024 (эталон среза)."""
    assert gfc_vologda.status == "ok"
    assert gfc_vologda.loss_pixels == 7977
    assert sum(gfc_vologda.by_year_pixels.values()) == 7977
    # Фактическая разбивка по годам из растра GFC.
    assert gfc_vologda.by_year_pixels == {
        2020: 457,
        2021: 5057,
        2022: 3,
        2023: 863,
        2024: 1597,
    }
    # Площадь пикселя GFC ~0.0395 га; 7977 пикселей дают ~315 га.
    assert 300.0 < gfc_vologda.loss_area_ha < 330.0


@pytest.mark.requires_data
def test_gfc_intersection_absent_returns_status(aoi_polygons) -> None:
    """Полигон вне растра даёт статус без исключения."""
    far_square = Polygon(
        [(0.0, 0.0), (0.01, 0.0), (0.01, 0.01), (0.0, 0.01)]
    )
    result = gfc_loss(far_square, "RU_TVER_01")

    assert result.status == "no_intersection"
    assert result.loss_pixels == 0
    assert result.loss_area_ha == 0.0


@pytest.mark.requires_data
def test_gfc_missing_raster_returns_status(aoi_polygons, tmp_path: Path) -> None:
    """Отсутствующий растр GFC не приводит к исключению."""
    result = gfc_loss(
        aoi_polygons["RU_TVER_01"], "RU_TVER_01", data_dir=tmp_path
    )

    assert result.status == "missing_raster"
    assert result.loss_pixels == 0


# --------------------------------------------------------------------------
# MODIS
# --------------------------------------------------------------------------


@pytest.mark.requires_data
def test_modis_counts_match_reference(modis_results) -> None:
    """MODIS: 60/88 центров для Мордовии-03 и 88/88 для Мордовии-04."""
    mordovia_03 = modis_results["RU_MORDOVIA_03"]
    mordovia_04 = modis_results["RU_MORDOVIA_04"]

    assert mordovia_03.status == "ok"
    assert mordovia_03.pixel_centers_in_aoi == 88
    assert mordovia_03.valid_pixel_centers_in_aoi == 88
    assert mordovia_03.burned_pixel_centers_in_aoi == 60
    assert mordovia_03.burned_area_ha > 0

    assert mordovia_04.status == "ok"
    assert mordovia_04.pixel_centers_in_aoi == 88
    assert mordovia_04.valid_pixel_centers_in_aoi == 88
    assert mordovia_04.burned_pixel_centers_in_aoi == 88
    assert mordovia_04.burned_area_ha > 0


@pytest.mark.requires_data
def test_modis_dates_and_uncertainty_match_events(modis_results) -> None:
    """Даты и погрешности MODIS совпадают с эталоном events.csv."""
    mordovia_03 = modis_results["RU_MORDOVIA_03"]
    assert mordovia_03.date_min == date(2021, 8, 5)
    assert mordovia_03.date_max == date(2021, 8, 22)
    assert mordovia_03.uncertainty_days_min == 1
    assert mordovia_03.uncertainty_days_max == 7

    mordovia_04 = modis_results["RU_MORDOVIA_04"]
    assert mordovia_04.date_min == date(2021, 8, 3)
    assert mordovia_04.date_max == date(2021, 8, 8)
    assert mordovia_04.uncertainty_days_min == 2
    assert mordovia_04.uncertainty_days_max == 10


@pytest.mark.requires_data
def test_modis_without_tiles_is_empty(modis_results) -> None:
    """У AOI без каталога MODIS — пустой результат с понятным статусом."""
    tver = modis_results["RU_TVER_01"]
    assert tver.status == "no_scene"
    assert tver.burned_pixel_centers_in_aoi == 0
    assert tver.date_min is None and tver.date_max is None


# --------------------------------------------------------------------------
# Sentinel-2
# --------------------------------------------------------------------------


@pytest.mark.requires_data
def test_sentinel2_excludes_cloudy_scene(aoi_polygons) -> None:
    """Сцена 2021-09-12 не выбирается даже если указана явно."""
    result = sentinel2_dnbr(
        "RU_MORDOVIA_03",
        date(2021, 9, 12),
        2022,
        polygon=aoi_polygons["RU_MORDOVIA_03"],
    )

    assert result.status == "ok"
    assert result.before_date not in BLOCKED_SCENE_DATES
    assert "20210912" not in (result.before_item or "")
    assert result.after_date is not None and result.after_date.year == 2022


@pytest.mark.requires_data
def test_sentinel2_band_order_from_metadata(sentinel_mordovia) -> None:
    """NIR/SWIR определены по метаданным: B8A и B12, а не угаданы."""
    assert sentinel_mordovia.status == "ok"
    assert sentinel_mordovia.band_order == [
        "B02",
        "B03",
        "B04",
        "B8A",
        "B11",
        "B12",
    ]
    assert sentinel_mordovia.nir_band == "B8A"
    assert sentinel_mordovia.swir_band == "B12"


@pytest.mark.requires_data
def test_sentinel2_dnbr_is_finite(sentinel_mordovia) -> None:
    """dNBR на летней паре сцен конечен, площадь затронутой территории > 0."""
    result = sentinel_mordovia
    for name in (
        "dnbr_min",
        "dnbr_mean",
        "dnbr_median",
        "dnbr_max",
        "dnbr_std",
    ):
        value = getattr(result, name)
        assert value is not None and math.isfinite(value), name

    assert result.dnbr_min <= result.dnbr_median <= result.dnbr_max
    assert 0 < result.affected_pixel_centers <= result.valid_pixel_centers_in_aoi
    assert 0 < result.affected_area_ha <= result.valid_area_ha


@pytest.mark.requires_data
def test_sentinel2_scl_mask_is_applied(aoi_polygons) -> None:
    """Маска SCL убирает облачные/невалидные пиксели (Вологда/Тверь)."""
    result = sentinel2_dnbr(
        "RU_TVER_01",
        2019,
        2022,
        polygon=aoi_polygons["RU_TVER_01"],
    )

    assert result.status == "ok"
    assert 0 < result.valid_pixel_centers_in_aoi < result.pixel_centers_in_aoi


@pytest.mark.requires_data
def test_sentinel2_no_scene_pair_returns_status(aoi_polygons) -> None:
    """Годы без подходящих сцен дают статус ``no_scene`` без исключения."""
    result = sentinel2_dnbr(
        "RU_MORDOVIA_03",
        2015,
        2016,
        polygon=aoi_polygons["RU_MORDOVIA_03"],
    )

    assert result.status == "no_scene"
    assert result.valid_pixel_centers_in_aoi == 0


# --------------------------------------------------------------------------
# Инварианты площади и сеток (на синтетике)
# --------------------------------------------------------------------------


def test_center_pixel_areas_invariant() -> None:
    """Площадь — пересечение пикселей с полигоном; 0 ≤ area ≤ N·S_px, монотонна."""
    transform = from_origin(32.9, 56.63, 0.001, 0.001)
    shape = (4, 4)
    polygon = box(32.9, 56.6275, 32.9025, 56.63)
    areas, inside = _center_pixel_areas(transform, shape, polygon, "EPSG:4326")

    assert areas.shape == shape
    assert (areas >= 0.0).all()
    assert (areas[~inside] == 0.0).all()

    # Полная площадь пикселя — верхняя граница (тот же расчёт без клиппинга).
    cover = box(32.899, 56.626, 32.905, 56.631)
    max_pixel_area = float(
        pixel_areas_ha(transform, shape, cover, raster_crs="EPSG:4326").max()
    )

    mask = np.zeros(shape, dtype=bool)
    previous = 0.0
    for row, col in zip(*np.nonzero(inside)):
        mask[row, col] = True
        current = float(areas[mask].sum())
        assert current >= previous - 1e-12, "площадь не должна убывать"
        assert 0.0 <= current <= mask.sum() * max_pixel_area + 1e-9
        previous = current


def test_modis_qa_mask_is_discriminating() -> None:
    """Правило qa & 0b11 == 0b11 различает значения {0, 1, 2, 3}."""
    qa = np.array([0, 1, 2, 3], dtype=np.uint8)
    assert _modis_qa_valid(qa).tolist() == [False, False, False, True]


def _write_single_band(
    path: Path, values: np.ndarray, *, transform, dtype: str
) -> None:
    """Пишет одномасковый GeoTIFF для синтетических тестов."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=values.shape[0],
        width=values.shape[1],
        count=1,
        dtype=dtype,
        crs="EPSG:4326",
        transform=transform,
    ) as dst:
        dst.write(values.astype(dtype), 1)


def _write_reflectance(
    path: Path, *, transform, shape: tuple[int, int] = (3, 3)
) -> None:
    """Пишет 6-канальный reflectance Sentinel-2 с описаниями полос."""
    names = ["B02", "B03", "B04", "B8A", "B11", "B12"]
    data = np.zeros((len(names), *shape), dtype="float32")
    data[3] = 0.5  # B8A (NIR)
    data[5] = 0.2  # B12 (SWIR)
    path.parent.mkdir(parents=True, exist_ok=True)
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=shape[0],
        width=shape[1],
        count=len(names),
        dtype="float32",
        crs="EPSG:4326",
        transform=transform,
    ) as dst:
        dst.write(data)
        for index, name in enumerate(names, start=1):
            dst.set_band_description(index, name)


def _write_scenes(path: Path, rows: list[dict[str, str]]) -> None:
    """Пишет scenes.csv с обязательными колонками."""
    fields = (
        "aoi_id",
        "item_id",
        "datetime_utc",
        "reflectance_path",
        "scl_path",
    )
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def test_sentinel2_scl_grid_mismatch_returns_status(tmp_path: Path) -> None:
    """Несовпадение сетки SCL и reflectance — статус, а не ValueError/IndexError."""
    aoi_id = "SYNTH"
    transform = from_origin(32.9, 56.63, 0.001, 0.001)
    folder = tmp_path / aoi_id
    _write_reflectance(folder / "before_refl.tif", transform=transform)
    _write_reflectance(folder / "after_refl.tif", transform=transform)
    # SCL другой формы — проверка должна вернуть статус до np.isin.
    _write_single_band(
        folder / "before_scl.tif",
        np.full((2, 2), 4, dtype=np.uint8),
        transform=transform,
        dtype="uint8",
    )
    _write_single_band(
        folder / "after_scl.tif",
        np.full((2, 2), 4, dtype=np.uint8),
        transform=transform,
        dtype="uint8",
    )
    _write_scenes(
        tmp_path / "scenes.csv",
        [
            {
                "aoi_id": aoi_id,
                "item_id": "S2B_20190701",
                "datetime_utc": "2019-07-01T10:00:00Z",
                "reflectance_path": f"{aoi_id}/before_refl.tif",
                "scl_path": f"{aoi_id}/before_scl.tif",
            },
            {
                "aoi_id": aoi_id,
                "item_id": "S2B_20220701",
                "datetime_utc": "2022-07-01T10:00:00Z",
                "reflectance_path": f"{aoi_id}/after_refl.tif",
                "scl_path": f"{aoi_id}/after_scl.tif",
            },
        ],
    )

    result = sentinel2_dnbr(
        aoi_id,
        2019,
        2022,
        polygon=box(32.9, 56.627, 32.903, 56.63),
        data_dir=tmp_path,
    )

    assert result.status == "grid_mismatch"
    assert result.valid_pixel_centers_in_aoi == 0


def test_modis_grid_mismatch_returns_status(tmp_path: Path) -> None:
    """Несовпадение формы QA/Burn_Date — статус, а не ValueError/IndexError."""
    aoi_id = "SYNTH"
    base = "MCD64A1.A2021213.h18v04.061"
    folder = tmp_path / aoi_id / "MODIS"
    transform = from_origin(10.0, 60.0, 0.01, 0.01)
    _write_single_band(
        folder / f"{base}_Burn_Date.tif",
        np.full((3, 3), 5, dtype=np.uint8),
        transform=transform,
        dtype="uint8",
    )
    _write_single_band(
        folder / f"{base}_Burn_Date_Uncertainty.tif",
        np.full((3, 3), 1, dtype=np.uint8),
        transform=transform,
        dtype="uint8",
    )
    # QA другой формы — проверка должна вернуть статус до индексации.
    _write_single_band(
        folder / f"{base}_QA.tif",
        np.full((2, 2), 3, dtype=np.uint8),
        transform=transform,
        dtype="uint8",
    )

    result = modis_burn(
        box(10.0, 59.97, 10.03, 60.0), aoi_id, data_dir=tmp_path
    )

    assert result.status == "grid_mismatch"
    assert result.burned_pixel_centers_in_aoi == 0


# --------------------------------------------------------------------------
# GeoJSON-фичи и cause_status
# --------------------------------------------------------------------------


@pytest.mark.requires_data
def test_features_match_report_contract(features_mordovia) -> None:
    """Каждая фича — GeoJSON Feature, properties валидируются контрактом S1."""
    assert features_mordovia, "для Мордовии-03 ожидались изменения"

    allowed = set(ChangeProperties.model_fields)

    for feature in features_mordovia:
        assert feature["type"] == "Feature"
        # Геометрия не запрошена — фича остаётся без неё (контракт optional).
        assert feature["geometry"] is None
        properties = feature["properties"]
        assert set(properties) == allowed
        validated = ChangeProperties(**properties)
        ChangeFeature(geometry=None, properties=validated)
        assert validated.area_ha > 0
        assert validated.date_max >= validated.date_min
        assert 0.0 <= validated.share_of_total <= 1.0
        assert validated.delta_c_tc <= 0.0

    total_share = sum(item["properties"]["share_of_total"] for item in features_mordovia)
    assert total_share == pytest.approx(1.0, abs=1e-9)


@pytest.mark.requires_data
def test_features_confirm_fire_cause(features_mordovia) -> None:
    """Пожар MODIS подтверждён, у GFC/MODIS общий год потери."""
    confirmed = [
        item
        for item in features_mordovia
        if item["properties"]["cause_status"] == CauseStatus.CONFIRMED.value
    ]
    assert confirmed, "ожидалось прямое подтверждение причины пожаром"
    assert any(
        "MODIS MCD64A1" in " ".join(item["properties"]["evidence"])
        for item in confirmed
    )


@pytest.mark.requires_data
def test_features_without_confirmation_are_not_established(aoi_polygons) -> None:
    """Без MODIS-пожара причина не устанавливается (Вологда)."""
    features = changes_features(
        "RU_VOLOGDA_02", aoi_polygons["RU_VOLOGDA_02"]
    )

    assert features, "у Вологды есть потери GFC и изменения dNBR"
    assert all(
        item["properties"]["cause_status"] == CauseStatus.NOT_ESTABLISHED.value
        for item in features
    )


def test_features_empty_when_no_intersection() -> None:
    """Полигон вне данных не даёт фич и не бросает исключений."""
    far_square = Polygon(
        [(0.0, 0.0), (0.01, 0.0), (0.01, 0.01), (0.0, 0.01)]
    )
    features = changes_features("RU_TVER_01", far_square)

    assert features == []


def test_normalize_shares_never_exceed_one() -> None:
    """Сумма shares не превышает 1 даже при перекрытии источников."""
    deltas = [-10.0, -20.0, -30.0]

    # Без total нормируем на сумму |ΔC| — ровно 1.
    assert sum(_normalize_shares(deltas)) == pytest.approx(1.0)

    # total меньше суммы вкладов: shares масштабируются вниз, сумма = 1.
    capped = _normalize_shares(deltas, total=20.0)
    assert sum(capped) <= 1.0 + 1e-12
    assert sum(capped) == pytest.approx(1.0)

    # total больше суммы вкладов: сумма < 1, ничего не раздувается.
    assert sum(_normalize_shares(deltas, total=100.0)) < 1.0
    # Нулевые вклады безопасны.
    assert _normalize_shares([0.0, 0.0]) == [0.0, 0.0]


@pytest.mark.requires_data
def test_features_warn_about_source_overlap(features_mordovia) -> None:
    """В evidence каждой фичи есть предупреждение о перекрытии и share ≤ 1."""
    total_share = sum(
        item["properties"]["share_of_total"] for item in features_mordovia
    )
    assert total_share <= 1.0 + 1e-12
    for item in features_mordovia:
        assert SOURCE_OVERLAP_WARNING in item["properties"]["evidence"]


# --------------------------------------------------------------------------
# CF_AGB и геометрия фич
# --------------------------------------------------------------------------


@pytest.mark.requires_data
def test_cf_agb_scales_delta_c_proportionally(aoi_polygons) -> None:
    """Удвоение CF_AGB удваивает |delta_c_tc|: ΔC пропорционален коэффициенту."""
    polygon = aoi_polygons["RU_TVER_01"]
    base = changes_features("RU_TVER_01", polygon, cf_agb=0.47)
    doubled = changes_features("RU_TVER_01", polygon, cf_agb=0.94)

    assert base and len(base) == len(doubled)
    for low, high in zip(base, doubled):
        assert low["properties"]["delta_c_tc"] < 0.0
        assert high["properties"]["delta_c_tc"] == pytest.approx(
            2.0 * low["properties"]["delta_c_tc"]
        )
        # В evidence указан фактически применённый коэффициент.
        assert any(
            "CF_AGB=0.94" in line for line in high["properties"]["evidence"]
        )


@pytest.mark.requires_data
def test_features_geometry_matches_area(features_mordovia_with_geometry) -> None:
    """Геометрия фичи — полигон пикселей, её площадь равна ``area_ha``."""
    assert features_mordovia_with_geometry, "ожидались изменения с геометрией"

    for feature in features_mordovia_with_geometry:
        geometry = feature["geometry"]
        assert geometry is not None, feature["properties"]["evidence"]
        assert geometry["type"] in ("Polygon", "MultiPolygon")

        area_ha = feature["properties"]["area_ha"]
        geometry_area_ha = polygon_area_ha(load_polygon(geometry))
        relative = abs(geometry_area_ha - area_ha) / area_ha
        assert relative <= GEOMETRY_AREA_TOLERANCE


@pytest.mark.requires_data
def test_features_geometry_lies_inside_aoi(
    features_mordovia_with_geometry, aoi_polygons
) -> None:
    """Геометрия события не выходит за полигон запроса."""
    aoi = aoi_polygons["RU_MORDOVIA_03"]
    for feature in features_mordovia_with_geometry:
        geometry = load_polygon(feature["geometry"])
        outside = geometry.difference(aoi)
        assert outside.is_empty or polygon_area_ha(outside) < 1e-6


def test_mask_geometry_skips_too_many_pixels() -> None:
    """Больше ``MAX_GEOMETRY_PIXELS`` пикселей — геометрия не строится."""
    mask = np.ones((MAX_GEOMETRY_PIXELS // 200 + 1, 200), dtype=bool)
    transform = from_origin(0.0, 1.0, 0.001, 0.001)

    geometry, reason = _mask_geometry(
        [(mask, transform, "EPSG:4326")], box(0.0, 0.0, 1.0, 1.0), 100.0
    )

    assert geometry is None
    assert str(MAX_GEOMETRY_PIXELS) in reason


def test_mask_geometry_requires_crs() -> None:
    """Без CRS растра геометрия не выдумывается — причина отказа."""
    mask = np.ones((2, 2), dtype=bool)
    transform = from_origin(0.0, 1.0, 0.001, 0.001)

    geometry, reason = _mask_geometry(
        [(mask, transform, None)], box(0.0, 0.0, 1.0, 1.0), 1.0
    )

    assert geometry is None
    assert "CRS" in reason


def test_mask_geometry_rejects_area_mismatch() -> None:
    """Площадь геометрии сверяется с ``area_ha``; выдумывать масштаб нельзя."""
    mask = np.zeros((2, 2), dtype=bool)
    mask[0, 0] = True
    transform = from_origin(0.0, 1.0, 0.001, 0.001)

    geometry, reason = _mask_geometry(
        [(mask, transform, "EPSG:4326")], box(0.0, 0.0, 1.0, 1.0), 100.0
    )

    assert geometry is None
    assert "расходится" in reason

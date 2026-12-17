"""Тесты сетевого конвейера E2b-2: «остаток» запроса вне AOI.

По умолчанию сеть не используется: удалённая материализация подменяется
копированием локальных клипов ``app/data/RU_TVER_01`` во временный каталог
``REQUESTS_DIR``. Один живой smoke помечен ``requires_network`` и запускается
только при ``RUN_NETWORK_TESTS=1``.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest
import rasterio
import shapely
from shapely.geometry import MultiPolygon, Polygon, box, shape

from app.api.schemas.report import ReportStatus
from app.api.schemas.request import CalculateRequest
from app.core import clip, download
from app.core.coverage import CoverageResult
from app.core.params import load_params
from app.core.reference import ReferenceData
from app.service import calc_service, remote_part
from app.service.calc_service import calculate
from conftest import requires_data
from scripts.carbon_units import Params


@pytest.fixture(autouse=True)
def _network_opt_in(monkeypatch):
    """Конвейер в тестах включён явно: боевой дефолт — офлайн."""
    monkeypatch.setenv("DOWNLOAD_ENABLED", "1")
    monkeypatch.setenv("CCI_LICENSE_ACCEPTED", "1")

# Квадрат на западной кромке растра CCI Твери: внутри покрытия источников,
# но вне полигона AOI (AOI начинается с 32.91).
LITTLE_RECT = box(32.9094, 56.599, 32.9100, 56.62)

# Прямоугольник вне всех AOI, но внутри общего региона покрытия 30–50/50–60.
OUTSIDE_AOI_RECT = box(33.0, 56.6, 33.01, 56.61)

# Образец предупреждения об обрезке (как в coverage.coverage_for_polygon).
CLIP_WARNING = (
    "территория обрезана до покрытия источников: "
    "запрошено 20.00 га, использовано 8.62 га"
)


def _geojson(geometry) -> dict:
    """GeoJSON-геометрия для ``CalculateRequest``."""
    payload = json.loads(shapely.to_geojson(geometry))
    return {"type": payload["type"], "coordinates": payload["coordinates"]}


def _tver_polygon(data_dir: Path):
    """Полигон AOI RU_TVER_01 из ``areas.geojson``."""
    payload = json.loads((data_dir / "areas.geojson").read_text(encoding="utf-8"))
    for feature in payload["features"]:
        if feature.get("properties", {}).get("aoi_id") == "RU_TVER_01":
            return shape(feature["geometry"])
    raise AssertionError("RU_TVER_01 отсутствует в areas.geojson")


def _fake_materialize(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    modis: str = "empty",
):
    """Подменяет сетевую материализацию копированием клипов Твери.

    ``modis``: ``"empty"`` — вернуть пустой список; ``"error"`` — упасть,
    чтобы проверить best-effort-предупреждение вспомогательного слоя.
    """

    def fake_cci(
        base,
        aoi_key,
        polygon_or_bbox,
        years,
        *,
        session=None,
        tile_key="N60E030",
    ):
        target = Path(base) / aoi_key
        target.mkdir(parents=True, exist_ok=True)
        paths = []
        for year in years:
            source = data_dir / "RU_TVER_01" / f"CCI_Biomass_{int(year)}.tif"
            target_path = target / f"CCI_Biomass_{int(year)}.tif"
            shutil.copy(source, target_path)
            with rasterio.open(target_path, "r+") as dst:
                dst.update_tags(
                    bbox=json.dumps(list(polygon_or_bbox.bounds)),
                    tile_keys=json.dumps([tile_key]),
                )
            paths.append(target_path)
        return paths

    def fake_gfc(
        base,
        aoi_key,
        polygon_or_bbox,
        *,
        session=None,
        tile_key="60N_030E",
    ):
        target = Path(base) / aoi_key
        target.mkdir(parents=True, exist_ok=True)
        target_path = target / clip.GFC_FILENAME
        shutil.copy(data_dir / "RU_TVER_01" / clip.GFC_FILENAME, target_path)
        with rasterio.open(target_path, "r+") as dst:
            dst.update_tags(
                bbox=json.dumps(list(polygon_or_bbox.bounds)),
                tile_keys=json.dumps([tile_key]),
            )
        return target_path

    def fake_modis(*args, **kwargs):
        if modis == "error":
            raise RuntimeError("MODIS недоступен в тесте")
        return []

    monkeypatch.setattr(remote_part.clip, "materialize_cci", fake_cci)
    monkeypatch.setattr(remote_part.clip, "materialize_gfc", fake_gfc)
    monkeypatch.setattr(remote_part.clip, "materialize_modis", fake_modis)


def _fake_coverage(
    monkeypatch: pytest.MonkeyPatch,
    *,
    clipped: bool,
    warnings: tuple[str, ...] = (),
):
    """Подменяет проверку покрытия фиксированной эффективной геометрией."""

    def fake(polygon_or_mapping):
        if isinstance(polygon_or_mapping, dict):
            geometry = shape(polygon_or_mapping)
        else:
            geometry = polygon_or_mapping
        return CoverageResult(
            requested_bbox=tuple(float(value) for value in geometry.bounds),
            effective_bbox=tuple(float(value) for value in LITTLE_RECT.bounds),
            effective_geometry=LITTLE_RECT,
            clipped=clipped,
            products=(),
            warnings=warnings,
        )

    monkeypatch.setattr(remote_part.coverage, "coverage_for_polygon", fake)


def _request(
    geometry,
    *,
    year_start: int = 2019,
    year_end: int = 2024,
    aoi_ids: list[str] | None = None,
) -> CalculateRequest:
    return CalculateRequest(
        geometry=_geojson(geometry) if not isinstance(geometry, dict) else geometry,
        year_start=year_start,
        year_end=year_end,
        aoi_ids=aoi_ids,
    )


# ------------------------------ основной путь ------------------------------


@requires_data
def test_calculate_remote_pipeline_uses_local_clips(
    tmp_path: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    """Остаток вне AOI считается по скачанным клипам, Q и источники на месте."""
    monkeypatch.setenv("REQUESTS_DIR", str(tmp_path / "requests"))
    _fake_materialize(data_dir, monkeypatch)
    _fake_coverage(monkeypatch, clipped=False)

    report = calculate(_request(LITTLE_RECT))

    assert report.status in (ReportStatus.OK, ReportStatus.PARTIAL)
    assert isinstance(report.units.potential_units, int)
    # Синтетическая часть вошла в отчёт под ключом RECT_*.
    assert any(aoi_id.startswith("RECT_") for aoi_id in report.input.aoi_ids)
    assert report.stock.current_tc_ha is not None
    # Провенанс скачанных фрагментов: имя, uri и валидный sha256.
    downloaded = [source for source in report.sources if "(скачано)" in source.name]
    assert downloaded
    assert all(source.uri for source in downloaded)
    assert all(len(source.sha256) == 64 for source in downloaded)
    # Имена скачанных источников различают тайл продукта (F9).
    assert any("N60E030" in source.name for source in downloaded)
    # Обрезки не было — предупреждения о покрытии отсутствуют.
    assert not any("обрезана до покрытия" in text for text in report.warnings)


@requires_data
def test_calculate_reports_clipped_remote_warning(
    tmp_path: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    """Обрезка синтетического остатка попадает в ``report.warnings``."""
    monkeypatch.setenv("REQUESTS_DIR", str(tmp_path / "requests"))
    _fake_materialize(data_dir, monkeypatch)
    _fake_coverage(monkeypatch, clipped=True, warnings=(CLIP_WARNING,))

    report = calculate(_request(LITTLE_RECT))

    assert CLIP_WARNING in report.warnings
    # Предупреждение не дублируется.
    assert report.warnings.count(CLIP_WARNING) == 1


@requires_data
def test_remote_optional_layer_failure_is_only_a_warning(
    tmp_path: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    """Сбой MODIS (вспомогательный слой) не рушит расчёт и виден в warnings."""
    monkeypatch.setenv("REQUESTS_DIR", str(tmp_path / "requests"))
    _fake_materialize(data_dir, monkeypatch, modis="error")
    _fake_coverage(monkeypatch, clipped=False)

    report = calculate(_request(LITTLE_RECT))

    assert report.status in (ReportStatus.OK, ReportStatus.PARTIAL)
    assert any("MODIS" in text for text in report.warnings)
    assert report.stock.current_tc_ha is not None


@requires_data
def test_gfc_failure_is_only_a_warning(
    tmp_path: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    """404 тайла GFC — предупреждение, часть всё равно готова."""
    monkeypatch.setenv("REQUESTS_DIR", str(tmp_path / "requests"))
    _fake_materialize(data_dir, monkeypatch)
    _fake_coverage(monkeypatch, clipped=False)

    def boom(*args, **kwargs):
        raise download.TileNotFound(
            "ресурс не найден (HTTP 404): https://gfc.example/60N_010E.tif"
        )

    monkeypatch.setattr(remote_part.clip, "materialize_gfc", boom)

    part = remote_part.prepare_remote_part(
        LITTLE_RECT, _request(LITTLE_RECT), Params()
    )

    assert part is not None
    assert part.baseline_table is not None
    assert any("GFC" in text for text in part.warnings)
    assert any("404" in text for text in part.warnings)


def test_cleanup_requests_on_start_calls_cleanup(monkeypatch):
    """Старт API best-effort чистит устаревшие каталоги запросов."""
    from app.api import main as api_main

    calls: list[int] = []
    monkeypatch.setattr(
        api_main.remote_part,
        "_cleanup_stale_requests",
        lambda: calls.append(1) or [],
    )

    api_main._cleanup_requests_on_start()

    assert calls == [1]


def test_gfc_partial_warning_reports_missing_tiles(monkeypatch):
    """Неполная мозаика GFC даёт предупреждение о пропавших тайлах."""
    monkeypatch.setattr(
        remote_part.clip, "_tile_keys_tag", lambda path: ["60N_030E"]
    )

    warning = remote_part._gfc_partial_warning(
        Path("merged.tif"), ["60N_030E", "60N_040E"]
    )

    assert warning is not None
    assert "60N_040E" in warning
    assert "неполон" in warning


def test_gfc_sources_use_stored_tile_keys(monkeypatch):
    """Провенанс GFC берёт фактические тайлы из тега файла, а не из запроса."""
    from datetime import date as date_cls

    monkeypatch.setattr(remote_part, "sha256_file", lambda path: "a" * 64)
    monkeypatch.setattr(remote_part, "_band_source_urls", lambda path, band: [])
    monkeypatch.setattr(
        remote_part.clip, "_tile_keys_tag", lambda path: ["60N_030E"]
    )

    sources = remote_part._gfc_sources(
        Path("merged.tif"),
        ["60N_030E", "60N_040E"],
        date_cls(2026, 1, 1),
    )

    assert sources
    assert all("[60N_030E]" in source.name for source in sources)
    assert not any("[60N_040E]" in source.name for source in sources)


def test_gfc_partial_warning_none_when_all_tiles_present(monkeypatch):
    """Полная мозаика не даёт лишнего предупреждения."""
    monkeypatch.setattr(
        remote_part.clip,
        "_tile_keys_tag",
        lambda path: ["60N_030E", "60N_040E"],
    )

    assert remote_part._gfc_partial_warning(
        Path("merged.tif"), ["60N_030E", "60N_040E"]
    ) is None


def test_cci_tile_not_found_raises_domain_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """CCI 404 — доменная ``RemotePartError`` с причиной, не 500 и не кэш."""
    monkeypatch.setenv("REQUESTS_DIR", str(tmp_path / "requests"))
    _fake_coverage(monkeypatch, clipped=False)

    def not_found(*args, **kwargs):
        raise download.TileNotFound(
            "ресурс не найден (HTTP 404): https://cci.example/N60E030_2019_AGB.tif"
        )

    monkeypatch.setattr(remote_part.clip, "materialize_cci", not_found)

    with pytest.raises(remote_part.RemotePartError) as excinfo:
        remote_part.prepare_remote_part(
            LITTLE_RECT, _request(LITTLE_RECT), Params()
        )

    assert "CCI" in str(excinfo.value)
    assert "404" in str(excinfo.value)


# ------------------------------- fallback -------------------------------


@requires_data
def test_remote_pipeline_failure_falls_back_to_local_aoi(
    tmp_path: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    """Сеть отключена: расчёт идёт по локальному AOI, статус partial."""
    monkeypatch.setenv("REQUESTS_DIR", str(tmp_path / "requests"))
    monkeypatch.setenv("DOWNLOAD_ENABLED", "0")

    query = MultiPolygon([_tver_polygon(data_dir), OUTSIDE_AOI_RECT])
    report = calculate(_request(query))

    assert report.status is ReportStatus.PARTIAL
    assert report.status_reason
    assert "DOWNLOAD_ENABLED" in report.status_reason
    assert "RU_TVER_01" in report.input.aoi_ids
    assert not any(aoi_id.startswith("RECT_") for aoi_id in report.input.aoi_ids)
    assert isinstance(report.units.potential_units, int)


@requires_data
def test_remote_only_failure_is_failed_with_reason(
    tmp_path: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    """Остаток вне AOI без локальных частей: failed с причиной, не 500."""
    monkeypatch.setenv("REQUESTS_DIR", str(tmp_path / "requests"))
    monkeypatch.setenv("DOWNLOAD_ENABLED", "0")

    report = calculate(_request(OUTSIDE_AOI_RECT))

    assert report.status is ReportStatus.FAILED
    assert report.units.potential_units == 0
    assert "DOWNLOAD_ENABLED" in (report.status_reason or "")
    assert report.stock.current_tc_ha is None


# --------------- непокрытый остаток не теряется молча (F1) ---------------


@requires_data
def test_uncovered_leftover_with_local_aoi_is_partial_with_warning(
    tmp_path: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    """Остаток целиком вне покрытия: локальный AOI считается, статус partial."""
    monkeypatch.setenv("REQUESTS_DIR", str(tmp_path / "requests"))
    # Далёкий прямоугольник выше footprint CCI/GFC (85–86° с.ш.).
    query = MultiPolygon([_tver_polygon(data_dir), box(0.0, 85.0, 1.0, 86.0)])

    report = calculate(_request(query))

    assert report.status is ReportStatus.PARTIAL
    assert "RU_TVER_01" in report.input.aoi_ids
    uncovered = [
        text
        for text in report.warnings
        if "часть запроса вне покрытия источников не рассчитана:" in text
    ]
    assert uncovered
    assert "га" in uncovered[0]
    assert "вне покрытия источников" in (report.status_reason or "")
    # Никаких синтетических частей не появилось.
    assert not any(aoi_id.startswith("RECT_") for aoi_id in report.input.aoi_ids)


@requires_data
def test_uncovered_remote_only_is_failed_not_silent_ok(
    tmp_path: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    """Нет локальных частей и остаток вне покрытия: failed с причиной."""
    monkeypatch.setenv("REQUESTS_DIR", str(tmp_path / "requests"))

    report = calculate(_request(box(0.0, 85.0, 1.0, 86.0)))

    assert report.status is ReportStatus.FAILED
    assert "вне покрытия источников" in (report.status_reason or "")
    assert any(
        "часть запроса вне покрытия источников не рассчитана:" in text
        for text in report.warnings
    )


@requires_data
def test_reference_baseline_not_mutated_by_remote_merge(
    tmp_path: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    """Слияние строк остатка не мутирует общий ``ReferenceData.baseline_table``."""
    monkeypatch.setenv("REQUESTS_DIR", str(tmp_path / "requests"))
    _fake_materialize(data_dir, monkeypatch)
    _fake_coverage(monkeypatch, clipped=False)

    reference = ReferenceData.from_csv(data_dir=data_dir)
    before = reference.fingerprint()
    before_keys = reference.baseline_table.keys()

    report = calculate(_request(LITTLE_RECT), reference=reference)

    assert any(aoi_id.startswith("RECT_") for aoi_id in report.input.aoi_ids)
    assert reference.fingerprint() == before
    assert reference.baseline_table.keys() == before_keys


@requires_data
def test_tiny_leftover_does_not_call_remote_pipeline(
    tmp_path: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    """Крошечный (<0.01 га) осколок разности не запускает сеть."""
    monkeypatch.setenv("REQUESTS_DIR", str(tmp_path / "requests"))
    calls: list[str] = []

    def forbidden(*args, **kwargs):
        calls.append("called")
        raise AssertionError("конвейер не должен вызываться для осколка")

    monkeypatch.setattr(remote_part, "prepare_remote_part", forbidden)
    tiny = box(33.0, 56.6, 33.000001, 56.600001)
    query = MultiPolygon([_tver_polygon(data_dir), tiny])

    report = calculate(_request(query))

    assert calls == []
    assert "RU_TVER_01" in report.input.aoi_ids
    assert not any(aoi_id.startswith("RECT_") for aoi_id in report.input.aoi_ids)


@requires_data
def test_remote_calculation_does_not_write_app_data(
    tmp_path: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    """Материализация остатка пишет в ``REQUESTS_DIR``, не в ``app/data``."""
    monkeypatch.setenv("REQUESTS_DIR", str(tmp_path / "requests"))
    _fake_materialize(data_dir, monkeypatch)
    _fake_coverage(monkeypatch, clipped=False)

    before = {
        path: path.stat().st_mtime_ns
        for path in data_dir.rglob("*")
        if path.is_file()
    }
    calculate(_request(LITTLE_RECT))
    after = {
        path: path.stat().st_mtime_ns
        for path in data_dir.rglob("*")
        if path.is_file()
    }

    assert after == before


@requires_data
def test_signed_url_is_masked_in_remote_warning(
    tmp_path: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    """SAS/подпись в тексте ошибки не попадает в warnings/status_reason."""
    monkeypatch.setenv("REQUESTS_DIR", str(tmp_path / "requests"))
    _fake_coverage(monkeypatch, clipped=False)

    def boom(*args, **kwargs):
        raise RuntimeError(
            "сбой загрузки https://blob.example/data.tif?sv=SECRET&sig=SIGNATURE"
        )

    monkeypatch.setattr(remote_part.clip, "materialize_cci", boom)

    report = calculate(_request(LITTLE_RECT))

    text = " ".join([report.status_reason or "", *report.warnings])
    assert "SECRET" not in text
    assert "SIGNATURE" not in text
    assert "sig=" not in text
    assert "?…" in text


def test_remote_area_limit_raises_domain_error(monkeypatch):
    """Площадь остатка больше лимита — понятная ошибка, не 500."""
    monkeypatch.setenv("REMOTE_MAX_AREA_HA", "0.01")
    request = CalculateRequest(
        geometry=_geojson(LITTLE_RECT), year_start=2019, year_end=2024
    )

    with pytest.raises(remote_part.RemotePartError) as excinfo:
        remote_part.prepare_remote_part(LITTLE_RECT, request, Params())

    assert "REMOTE_MAX_AREA_HA" in str(excinfo.value)


def test_remote_parts_limit_returns_reason_without_pipeline(monkeypatch):
    """Слишком много частей остатка: конвейер не запускается, причина понятна."""
    monkeypatch.setenv("REMOTE_MAX_PARTS", "2")
    boxes = [
        box(33.0 + index * 0.002, 56.6, 33.001 + index * 0.002, 56.601)
        for index in range(3)
    ]
    query = MultiPolygon(boxes)
    request = CalculateRequest(
        geometry=_geojson(query), year_start=2019, year_end=2024
    )
    monkeypatch.setattr(
        remote_part,
        "prepare_remote_part",
        lambda *args, **kwargs: pytest.fail("конвейер не должен запускаться"),
    )

    parts, warnings, reasons = calc_service._prepare_remote_parts(
        query, {}, request, Params(), session=None
    )

    assert parts == []
    assert warnings == reasons
    assert any("REMOTE_MAX_PARTS" in text for text in reasons)


@requires_data
def test_baseline_missing_blocks_remote_materialization(
    tmp_path: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    """Без baseline сетевой конвейер не запускается и ``data_fragment`` не пишется."""
    requests_dir = tmp_path / "requests"
    monkeypatch.setenv("REQUESTS_DIR", str(requests_dir))
    calls: list[str] = []

    def forbidden(*args, **kwargs):
        calls.append("called")
        raise AssertionError("конвейер не должен запускаться без baseline")

    monkeypatch.setattr(remote_part, "prepare_remote_part", forbidden)

    reference = ReferenceData.from_csv(data_dir=data_dir)
    reference.baseline_table = None
    reference.baseline_error = "пустой baseline.csv"

    report = calculate(_request(LITTLE_RECT), reference=reference)

    assert calls == []
    assert report.status is ReportStatus.FAILED
    assert "базовой линии" in (report.status_reason or "")
    assert not requests_dir.exists()


def test_cleanup_stale_requests_removes_only_request_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Удаляются только старые каталоги-хэши; прочее не трогается."""
    root = tmp_path / "requests"
    root.mkdir()
    old = root / ("a" * 16)
    fresh = root / ("b" * 16)
    foreign = root / "not-a-request"
    keep_file = root / "readme.txt"
    for path in (old, fresh, foreign):
        path.mkdir()
    keep_file.write_text("x", encoding="utf-8")
    now = 1_700_000_000.0
    old_ts = now - 3 * 86400
    for path in (old, foreign, keep_file):
        os.utime(path, (old_ts, old_ts))
    os.utime(fresh, (now, now))
    monkeypatch.setenv("REQUESTS_DIR", str(root))
    monkeypatch.setenv("REMOTE_CACHE_TTL_DAYS", "1")

    removed = remote_part._cleanup_stale_requests(now=now)

    assert removed == [old]
    assert not old.exists()
    assert fresh.exists()
    assert foreign.exists()
    assert keep_file.exists()


def test_cleanup_skips_filesystem_root(tmp_path: Path, monkeypatch):
    """Системный корень не чистится: защита от общих путей (best-effort)."""
    root = Path(tmp_path.anchor)
    monkeypatch.setenv("REQUESTS_DIR", str(root))

    assert remote_part._cleanup_stale_requests(now=1_700_000_000.0) == []


# ------------------------- параметры входа конвейера -------------------------


def test_prepare_remote_part_returns_uncovered_outside_coverage():
    """Полностью вне покрытия (>80° с.ш.) — ``RemotePartUncovered``, сеть не нужна."""
    geometry = box(0.0, 85.0, 1.0, 86.0)
    request = CalculateRequest(
        geometry=_geojson(geometry), year_start=2019, year_end=2024
    )

    with pytest.raises(remote_part.RemotePartUncovered) as excinfo:
        remote_part.prepare_remote_part(geometry, request, Params())

    assert excinfo.value.area_ha > 0
    assert "вне покрытия источников" in excinfo.value.reason


def test_prepare_remote_part_respects_download_flag(monkeypatch):
    """``DOWNLOAD_ENABLED=0`` — доменная ошибка с короткой причиной."""
    monkeypatch.setenv("DOWNLOAD_ENABLED", "0")
    request = CalculateRequest(
        geometry=_geojson(LITTLE_RECT), year_start=2019, year_end=2024
    )

    with pytest.raises(remote_part.RemotePartError) as excinfo:
        remote_part.prepare_remote_part(LITTLE_RECT, request, Params())

    assert "DOWNLOAD_ENABLED" in str(excinfo.value)


def test_prepare_remote_part_requires_cci_license(monkeypatch):
    """Без принятой лицензии CCI конвейер не качает данные."""
    monkeypatch.setenv("DOWNLOAD_ENABLED", "1")
    monkeypatch.setenv("CCI_LICENSE_ACCEPTED", "0")
    request = CalculateRequest(
        geometry=_geojson(LITTLE_RECT), year_start=2019, year_end=2024
    )

    with pytest.raises(remote_part.RemotePartError) as excinfo:
        remote_part.prepare_remote_part(LITTLE_RECT, request, Params())

    assert "лицензия CCI" in str(excinfo.value)


@requires_data
def test_prepare_remote_part_cache_first_with_download_disabled(
    tmp_path: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    """Готовые файлы + ``DOWNLOAD_ENABLED=0``: часть собирается без сети."""
    monkeypatch.setenv("REQUESTS_DIR", str(tmp_path / "requests"))
    _fake_coverage(monkeypatch, clipped=False)

    # Первый проход наполняет кэш подменённой материализацией (без сети).
    with pytest.MonkeyPatch.context() as patcher:
        _fake_materialize(data_dir, patcher)
        first = remote_part.prepare_remote_part(
            LITTLE_RECT, _request(LITTLE_RECT), Params()
        )
    assert first is not None
    assert first.data_dir.is_dir()

    # Второй проход: реальные clip-функции, сеть и лицензия запрещены.
    monkeypatch.setenv("DOWNLOAD_ENABLED", "0")
    monkeypatch.setenv("CCI_LICENSE_ACCEPTED", "0")
    network_calls: list[str] = []

    def forbidden(*args, **kwargs):
        network_calls.append("called")
        raise AssertionError("сеть не должна вызываться при готовых файлах")

    monkeypatch.setattr(download, "open_remote", forbidden)
    monkeypatch.setattr(download, "search_modis_items", forbidden)
    monkeypatch.setattr(download, "sign_modis", forbidden)
    monkeypatch.setattr(download.httpx, "get", forbidden)
    monkeypatch.setattr(download.httpx, "post", forbidden)
    monkeypatch.setattr(download.httpx, "head", forbidden)

    second = remote_part.prepare_remote_part(
        LITTLE_RECT, _request(LITTLE_RECT), Params()
    )

    assert second is not None
    assert second.key == first.key
    assert second.data_dir == first.data_dir
    assert network_calls == []


def test_prepare_remote_part_tiny_effective_is_uncovered(monkeypatch):
    """Effective непустая, но крошечная: ``RemotePartUncovered``, сеть не нужна."""
    tiny = box(32.95, 56.60, 32.9501, 56.6001)

    def fake(polygon_or_mapping):
        geometry = polygon_or_mapping
        return CoverageResult(
            requested_bbox=tuple(float(value) for value in geometry.bounds),
            effective_bbox=tuple(float(value) for value in tiny.bounds),
            effective_geometry=tiny,
            clipped=True,
            products=(),
            warnings=("территория обрезана до покрытия источников",),
        )

    monkeypatch.setattr(remote_part.coverage, "coverage_for_polygon", fake)
    monkeypatch.setattr(
        download,
        "open_remote",
        lambda url: pytest.fail("сеть не должна вызываться для крошечной части"),
    )

    with pytest.raises(remote_part.RemotePartUncovered) as excinfo:
        remote_part.prepare_remote_part(
            LITTLE_RECT, _request(LITTLE_RECT), Params()
        )

    assert excinfo.value.area_ha > 0
    assert excinfo.value.warnings


@requires_data
def test_provenance_failure_is_only_a_warning(
    tmp_path: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    """Сбой хэширования провенанса не рушит уже материализованную часть."""
    monkeypatch.setenv("REQUESTS_DIR", str(tmp_path / "requests"))
    _fake_materialize(data_dir, monkeypatch)
    _fake_coverage(monkeypatch, clipped=False)

    def boom(path):
        raise OSError("не удалось прочитать файл для хэша")

    monkeypatch.setattr(remote_part, "sha256_file", boom)

    part = remote_part.prepare_remote_part(
        LITTLE_RECT, _request(LITTLE_RECT), Params()
    )

    assert part is not None
    assert part.baseline_table is not None
    assert part.sources == []
    assert any("провенанс" in text for text in part.warnings)


# ---------------------- режим aoi_ids не ходит в сеть ----------------------


@requires_data
def test_aoi_ids_mode_never_calls_remote_pipeline(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    """С заданным ``aoi_ids`` остаток/сеть не используются (прежний путь)."""
    calls: list[str] = []

    def forbidden(*args, **kwargs):
        calls.append("called")
        raise AssertionError("сеть не должна вызываться при заданном aoi_ids")

    monkeypatch.setattr(remote_part, "prepare_remote_part", forbidden)

    query = MultiPolygon([_tver_polygon(data_dir), OUTSIDE_AOI_RECT])
    report = calculate(_request(query, aoi_ids=["RU_TVER_01"]))

    assert calls == []
    assert report.input.aoi_ids == ["RU_TVER_01"]
    assert not any(aoi_id.startswith("RECT_") for aoi_id in report.input.aoi_ids)


# ------------------------------ живой smoke ------------------------------


@pytest.mark.requires_data
@pytest.mark.requires_network
@pytest.mark.skipif(
    os.environ.get("RUN_NETWORK_TESTS") != "1",
    reason="живой сетевой тест: задайте RUN_NETWORK_TESTS=1",
)
def test_live_prepare_remote_part_tiny_polygon(
    tmp_path: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    """Реальная материализация крошечного прямоугольника внутри тайла."""
    monkeypatch.setenv("REQUESTS_DIR", str(tmp_path / "requests"))
    geometry = box(32.95, 56.60, 32.96, 56.61)
    request = CalculateRequest(
        geometry=_geojson(geometry), year_start=2019, year_end=2024
    )
    params = load_params(str(data_dir / "methodology" / "parameters.csv"))

    part = remote_part.prepare_remote_part(geometry, request, params)

    assert part is not None
    assert part.data_dir.is_dir()
    assert part.baseline_table is not None
    # CCI обязателен: должен появиться каждый год исторического/наблюдаемого ряда.
    years = {
        int(path.stem.rsplit("_", 1)[-1])
        for path in (part.data_dir / part.key).glob("CCI_Biomass_*.tif")
    }
    for year in (2015, 2019, 2024):
        assert year in years


def test_dateline_leftover_is_split_into_two_parts(monkeypatch):
    """Остаток через ±180 обрабатывается двумя частями (без bbox на 340°)."""
    polygon = Polygon(
        [[170.0, 60.0], [-170.0, 60.0], [-170.0, 70.0], [170.0, 70.0]]
    )
    request = CalculateRequest(
        geometry=_geojson(polygon), year_start=2019, year_end=2024
    )
    calls: list = []

    def fake_prepare(geometry, *args, **kwargs):
        calls.append(geometry)
        return None

    monkeypatch.setattr(remote_part, "prepare_remote_part", fake_prepare)

    parts, warnings, reasons = calc_service._prepare_remote_parts(
        polygon, {}, request, Params(), session=None
    )
    assert parts == []
    assert len(calls) == 2
    assert all(piece.bounds[2] - piece.bounds[0] < 180.0 for piece in calls)


def test_dateline_parts_counted_against_parts_limit(monkeypatch):
    """Одна полоса через ±180 даёт две части: лимит проверяется после split."""
    monkeypatch.setenv("REMOTE_MAX_PARTS", "1")
    polygon = Polygon(
        [[170.0, 60.0], [-170.0, 60.0], [-170.0, 70.0], [170.0, 70.0]]
    )
    request = CalculateRequest(
        geometry=_geojson(polygon), year_start=2019, year_end=2024
    )
    monkeypatch.setattr(
        remote_part,
        "prepare_remote_part",
        lambda *args, **kwargs: pytest.fail("конвейер не должен запускаться"),
    )

    parts, warnings, reasons = calc_service._prepare_remote_parts(
        polygon, {}, request, Params(), session=None
    )

    assert parts == []
    assert warnings == reasons
    assert any("REMOTE_MAX_PARTS" in text for text in reasons)


def test_cleanup_called_once_per_calculation(monkeypatch):
    """Очистка старого кэша идёт один раз на расчёт, а не на каждую часть."""
    boxes = [
        box(33.0 + index * 0.002, 56.6, 33.001 + index * 0.002, 56.601)
        for index in range(2)
    ]
    query = MultiPolygon(boxes)
    request = CalculateRequest(
        geometry=_geojson(query), year_start=2019, year_end=2024
    )
    cleanups: list[int] = []
    monkeypatch.setattr(
        remote_part,
        "_cleanup_stale_requests",
        lambda: cleanups.append(1) or [],
    )
    monkeypatch.setattr(
        remote_part, "prepare_remote_part", lambda *args, **kwargs: None
    )

    calc_service._prepare_remote_parts(
        query, {}, request, Params(), session=None
    )

    assert cleanups == [1]


def test_multipolygon_without_dateline_not_rejected(monkeypatch):
    """Легитимный MultiPolygon без дата-линии проходит guard антимеридиана."""
    geometry = MultiPolygon(
        [box(30.0, 50.0, 31.0, 51.0), box(40.0, 50.0, 41.0, 51.0)]
    )
    request = CalculateRequest(
        geometry=_geojson(geometry), year_start=2019, year_end=2024
    )

    # Дальше guard идёт покрытие: подменяем его сентинелом, чтобы не ходить в сеть.
    def fake_coverage(_geometry):
        raise RuntimeError("sentinel-coverage")

    monkeypatch.setattr(remote_part.coverage, "coverage_for_polygon", fake_coverage)

    with pytest.raises(remote_part.RemotePartError) as exc:
        remote_part.prepare_remote_part(geometry, request, Params())

    assert "sentinel-coverage" in exc.value.reason
    assert "±180" not in exc.value.reason

"""Тесты материализации окон E2a (без реальной сети).

Удалённые COG подменяются локальными синтетическими GeoTIFF; проверяются
схема выходных файлов, совместимость с ``stock``/``changes`` и провенанс
в ``data_fragment``.
"""

from __future__ import annotations

import json
import logging

import numpy as np
import pytest
import rasterio
from pyproj import CRS, Transformer
from rasterio.transform import Affine
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
from shapely.geometry import MultiPolygon, Polygon, box

from app.core import clip, download
from app.core.changes import gfc_loss, modis_burn
from app.core.stock import read_cci_year
from app.db import models, repository
from app.db.base import Base

# Небольшой тестовый участок в Твери.
POLYGON = box(32.92, 56.60, 32.94, 56.62)


@pytest.fixture(autouse=True)
def _network_opt_in(monkeypatch):
    """Материализация в тестах идёт с явно включённой сетью/лицензией."""
    monkeypatch.setenv("DOWNLOAD_ENABLED", "1")
    monkeypatch.setenv("CCI_LICENSE_ACCEPTED", "1")


@pytest.fixture()
def session() -> Session:
    """In-memory SQLite с источниками, на которые ссылается провенанс."""
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    db = factory()
    for source_id, product in (
        ("CCI_V7", "ESA CCI Biomass"),
        ("GFC_2025_V113", "Hansen GFC"),
        ("MODIS_MCD64A1_061", "MODIS MCD64A1"),
    ):
        db.add(models.Source(source_id=source_id, product=product))
    db.commit()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def _write_tile(
    path,
    array: np.ndarray,
    *,
    crs,
    transform: Affine,
    dtype: str,
    descriptions: tuple[str | None, ...],
    nodata: float | None = None,
    tags: dict | None = None,
):
    """Пишет синтетический GeoTIFF как «удалённый» тайл."""
    path.parent.mkdir(parents=True, exist_ok=True)
    count = array.shape[0]
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=array.shape[2],
        height=array.shape[1],
        count=count,
        dtype=dtype,
        crs=crs,
        transform=transform,
        nodata=nodata,
    ) as dst:
        dst.write(array)
        for index, description in enumerate(descriptions, start=1):
            if description:
                dst.set_band_description(index, description)
        if tags:
            dst.update_tags(**tags)
    return path


# ------------------------------- CCI -------------------------------


def test_cci_pair_retries_transient_mirror_error(monkeypatch):
    """Временный сбой зеркала повторяется вторым проходом, 404 — нет."""
    calls: list[str] = []

    class _Src:
        crs = CRS.from_epsg(4326)
        transform = Affine(0.001, 0.0, 32.9, 0.0, -0.001, 56.7)
        height = 10
        width = 10
        shape = (10, 10)
        dtypes = ("uint16",)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def window_transform(self, window):
            return self.transform

        def read(self, band=1, window=None):
            return np.ones((int(window.height), int(window.width)), dtype="uint16")

    def fake_open(url):
        calls.append(url)
        if len(calls) == 1:
            raise download.DownloadError("HTTP response code: 503")
        return _Src()

    monkeypatch.setattr(download, "open_remote", fake_open)
    monkeypatch.setenv("DOWNLOAD_MAX_ATTEMPTS", "2")
    monkeypatch.setenv("DOWNLOAD_RETRY_DELAY", "0.01")
    monkeypatch.setattr(clip.time, "sleep", lambda seconds: None)

    result = clip._read_cci_pair(
        ["https://agb.example/2015.tif"],
        ["https://sd.example/2015.tif"],
        (32.9, 56.6, 33.0, 56.7),
        2015,
    )

    assert result[5] == "https://agb.example/2015.tif"
    assert calls == [
        "https://agb.example/2015.tif",
        "https://agb.example/2015.tif",
        "https://sd.example/2015.tif",
    ]


def test_cci_pair_does_not_retry_permanent_error(monkeypatch):
    """Постоянная 4xx-ошибка не запускает повторные проходы по зеркалам."""
    calls: list[str] = []

    def fake_open(url):
        calls.append(url)
        raise download.PermanentDownloadError("HTTP 400")

    monkeypatch.setattr(download, "open_remote", fake_open)
    monkeypatch.setenv("DOWNLOAD_MAX_ATTEMPTS", "3")
    monkeypatch.setattr(clip.time, "sleep", lambda seconds: pytest.fail("не спать"))

    with pytest.raises(download.PermanentDownloadError, match="400"):
        clip._read_cci_pair(
            ["https://agb.example/2015.tif"],
            ["https://sd.example/2015.tif"],
            (32.9, 56.6, 33.0, 56.7),
            2015,
        )
    assert calls == ["https://agb.example/2015.tif"]


def test_cci_pair_does_not_retry_license_error(monkeypatch):
    """401/403 (LicenseNotAccepted) не повторяются и не маскируются."""
    calls: list[str] = []

    def fake_open(url):
        calls.append(url)
        raise download.LicenseNotAccepted("HTTP 403")

    monkeypatch.setattr(download, "open_remote", fake_open)
    monkeypatch.setenv("DOWNLOAD_MAX_ATTEMPTS", "3")
    monkeypatch.setattr(clip.time, "sleep", lambda seconds: pytest.fail("не спать"))

    with pytest.raises(download.LicenseNotAccepted):
        clip._read_cci_pair(
            ["https://agb.example/2015.tif"],
            ["https://sd.example/2015.tif"],
            (32.9, 56.6, 33.0, 56.7),
            2015,
        )
    assert calls == ["https://agb.example/2015.tif"]


def test_cci_pair_does_not_retry_all_404(monkeypatch):
    """Если все зеркала дали 404, повторного прохода нет."""
    calls: list[str] = []

    def fake_open(url):
        calls.append(url)
        raise download.TileNotFound("404")

    monkeypatch.setattr(download, "open_remote", fake_open)
    monkeypatch.setenv("DOWNLOAD_MAX_ATTEMPTS", "3")
    monkeypatch.setattr(clip.time, "sleep", lambda seconds: pytest.fail("не спать"))

    with pytest.raises(download.TileNotFound):
        clip._read_cci_pair(
            ["https://agb.example/2015.tif"],
            ["https://sd.example/2015.tif"],
            (32.9, 56.6, 33.0, 56.7),
            2015,
        )
    assert calls == ["https://agb.example/2015.tif"]


def test_materialize_cci_downloads_missing_years_in_parallel(
    tmp_path, monkeypatch
):
    """Несколько отсутствующих лет CCI скачиваются параллельно, порядок сохранён."""
    import threading

    monkeypatch.setenv("DOWNLOAD_ENABLED", "1")
    monkeypatch.setenv("CCI_LICENSE_ACCEPTED", "1")
    monkeypatch.setenv("DOWNLOAD_PARALLELISM", "2")
    active = 0
    max_active = 0
    lock = threading.Lock()
    barrier = threading.Barrier(2, timeout=5)
    transform = Affine(0.001, 0.0, 32.9, 0.0, -0.001, 56.7)

    def fake_pair(agb_candidates, sd_candidates, bbox, year):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        try:
            barrier.wait()
        finally:
            with lock:
                active -= 1
        return (
            np.full((10, 10), 100, dtype=np.uint16),
            np.full((10, 10), 10, dtype=np.uint16),
            transform,
            CRS.from_epsg(4326),
            "uint16",
            agb_candidates[0],
            sd_candidates[0],
        )

    monkeypatch.setattr(clip, "_read_cci_pair", fake_pair)
    base = tmp_path / "requests"
    paths = clip.materialize_cci(base, "RU_TVER_01", POLYGON, [2020, 2019])

    assert paths == [
        base / "RU_TVER_01" / "CCI_Biomass_2020.tif",
        base / "RU_TVER_01" / "CCI_Biomass_2019.tif",
    ]
    assert max_active == 2
    assert all(path.is_file() for path in paths)


def test_materialize_cci_multitile_years_parallel(tmp_path, monkeypatch):
    """Многоплиточная мозаика тоже скачивает годы параллельно."""
    import threading

    monkeypatch.setenv("DOWNLOAD_PARALLELISM", "2")
    active = 0
    max_active = 0
    lock = threading.Lock()
    barrier = threading.Barrier(2, timeout=5)

    def fake_year(base, aoi_key, bbox, year, tile_keys):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        try:
            barrier.wait()
        finally:
            with lock:
                active -= 1
        path = base / aoi_key / f"CCI_Biomass_{year}.tif"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
        return path

    monkeypatch.setattr(clip, "_materialize_cci_multi_year", fake_year)
    monkeypatch.setattr(clip, "_record_existing_cci", lambda *a, **k: None)
    base = tmp_path / "requests"
    paths = clip._materialize_cci_multi(
        base, "RECT_TEST", (30.0, 50.0, 40.0, 60.0), [2019, 2020],
        session=None, tile_keys=["N60E030", "N60E040"],
    )

    assert [path.name for path in paths] == [
        "CCI_Biomass_2019.tif",
        "CCI_Biomass_2020.tif",
    ]
    assert max_active == 2


def test_materialize_cci_schema_and_stock_compat(tmp_path, session, monkeypatch):
    """CCI: 2 канала AGB/AGB_SD в EPSG:4326 и чтение через ``stock``."""
    transform = Affine(0.0008888888888888889, 0.0, 32.9, 0.0, -0.0008888888888888889, 56.65)
    shape = (60, 60)
    agb = np.full((1, *shape), 100, dtype=np.uint16)
    sd = np.full((1, *shape), 10, dtype=np.uint16)
    agb_path = _write_tile(
        tmp_path / "remote_agb.tif", agb,
        crs="EPSG:4326", transform=transform, dtype="uint16", descriptions=("AGB",),
    )
    sd_path = _write_tile(
        tmp_path / "remote_sd.tif", sd,
        crs="EPSG:4326", transform=transform, dtype="uint16", descriptions=("AGB_SD",),
    )

    href_agb = download.build_hrefs("CCI_V7", "AGB", "N60E030", years=[2019])[0]
    href_sd = download.build_hrefs("CCI_V7", "AGB_SD", "N60E030", years=[2019])[0]
    mapping = {href_agb: agb_path, href_sd: sd_path}
    opened: list[str] = []

    def fake_open(url):
        opened.append(url)
        return rasterio.open(mapping[url])

    monkeypatch.setattr(download, "open_remote", fake_open)

    base = tmp_path / "requests"
    paths = clip.materialize_cci(
        base, "RU_TVER_01", POLYGON, [2019], session=session
    )
    assert len(paths) == 1
    output = base / "RU_TVER_01" / "CCI_Biomass_2019.tif"
    assert paths[0] == output

    with rasterio.open(output) as src:
        assert src.count == 2
        assert src.descriptions == ("AGB", "AGB_SD")
        assert src.dtypes == ("uint16", "uint16")
        assert src.crs == CRS.from_epsg(4326)
        assert src.nodata is None
        assert src.scales == (1.0, 1.0)
        assert tuple(src.transform)[:2] == (transform.a, transform.b)
        assert src.tags()["year"] == "2019"

    # Совместимость с реальным потребителем: stock читает файл без ошибок.
    stock = read_cci_year("RU_TVER_01", 2019, polygon=POLYGON, data_dir=base)
    assert stock.area_ha > 0.0
    assert stock.agb_t_ha == pytest.approx(100.0)

    # Провенанс: по строке на роль, повтор не дублирует и не трогает сеть.
    rows = repository.list_data_fragments(source_id="CCI_V7", session=session)
    assert {row["role"] for row in rows} == {"AGB", "AGB_SD"}
    assert all(row["sha256"] for row in rows)
    # В журнал пишется фактический bbox окна, а не bbox всего запроса.
    assert all(abs(row["bbox_west"] - POLYGON.bounds[0]) < 0.001 for row in rows)

    calls_before = len(opened)
    clip.materialize_cci(base, "RU_TVER_01", POLYGON, [2019], session=session)
    assert len(opened) == calls_before  # повтор не ходит в сеть
    total = session.scalar(select(func.count()).select_from(models.DataFragment))
    assert total == 2


def test_materialize_cci_falls_back_to_mirror(tmp_path, session, monkeypatch):
    """Сбой первого зеркала CCI переключает чтение на следующее.

    Провенанс пишет фактически использованный URL зеркала, а не основной.
    """
    transform = Affine(0.0008888888888888889, 0.0, 32.9, 0.0, -0.0008888888888888889, 56.65)
    shape = (60, 60)
    agb_path = _write_tile(
        tmp_path / "mirror_agb.tif",
        np.full((1, *shape), 100, dtype=np.uint16),
        crs="EPSG:4326", transform=transform, dtype="uint16", descriptions=("AGB",),
    )
    sd_path = _write_tile(
        tmp_path / "mirror_sd.tif",
        np.full((1, *shape), 10, dtype=np.uint16),
        crs="EPSG:4326", transform=transform, dtype="uint16", descriptions=("AGB_SD",),
    )
    monkeypatch.setenv(
        "CCI_URL_MIRRORS",
        "https://broken.example/{year}/{tile}_{role}.tif,"
        "https://mirror.example/{year}/{tile}_{role}.tif",
    )
    # Изолируем custom-провайдера (зеркала), чтобы не ходить в CEDA.
    monkeypatch.setenv("CCI_PROVIDER_ORDER", "custom")
    agb_candidates = download.href_candidates(
        "CCI_V7", "AGB", "N60E030", years=[2019]
    )[0]
    sd_candidates = download.href_candidates(
        "CCI_V7", "AGB_SD", "N60E030", years=[2019]
    )[0]
    mapping = {
        agb_candidates[1]: agb_path,
        sd_candidates[1]: sd_path,
    }
    opened: list[str] = []

    def fake_open(url):
        opened.append(url)
        if "broken.example" in url:
            raise download.DownloadError("первое зеркало недоступно")
        return rasterio.open(mapping[url])

    monkeypatch.setattr(download, "open_remote", fake_open)

    paths = clip.materialize_cci(
        tmp_path / "requests", "RU_TVER_01", POLYGON, [2019], session=session
    )
    assert len(paths) == 1
    assert agb_candidates[0] in opened
    assert agb_candidates[1] in opened
    with rasterio.open(paths[0]) as src:
        assert src.count == 2

    # В провенансе — фактически использованное зеркало, а не основной URL.
    rows = repository.list_data_fragments(source_id="CCI_V7", session=session)
    assert {row["url"] for row in rows} == {
        agb_candidates[1],
        sd_candidates[1],
    }


def test_materialize_cci_all_mirrors_404_raises_tile_not_found(
    tmp_path, monkeypatch
):
    """Все зеркала CCI дают 404 -> ``TileNotFound``, не общий ``DownloadError``."""
    def not_found(url):
        raise download.TileNotFound(f"ресурс не найден (HTTP 404): {url}")

    monkeypatch.setattr(download, "open_remote", not_found)

    with pytest.raises(download.TileNotFound) as excinfo:
        clip.materialize_cci(tmp_path, "RU_TVER_01", POLYGON, [2019])

    assert "CCI" in str(excinfo.value)
    assert "404" in str(excinfo.value)


def test_materialize_cci_rejects_bad_aoi(tmp_path, monkeypatch):
    """Недопустимый ``aoi_key`` отсекается до сетевых вызовов."""
    monkeypatch.setattr(
        download, "open_remote", lambda url: pytest.fail("сеть не должна вызываться")
    )
    with pytest.raises(ValueError):
        clip.materialize_cci(tmp_path, "../evil", POLYGON, [2019])


def test_materialize_cci_network_disabled(tmp_path, monkeypatch):
    """DOWNLOAD_ENABLED=0 -> DownloadError, ``open_remote`` не вызывается."""
    monkeypatch.setenv("DOWNLOAD_ENABLED", "0")
    monkeypatch.setattr(
        download, "open_remote", lambda url: pytest.fail("сеть не должна вызываться")
    )
    with pytest.raises(download.DownloadError, match="сеть отключена"):
        clip.materialize_cci(tmp_path, "RU_TVER_01", POLYGON, [2019])


def test_materialize_cci_reuses_existing_when_network_disabled(tmp_path, monkeypatch):
    """Cache-first: валидный готовый файл переиспользуется при DOWNLOAD_ENABLED=0."""
    monkeypatch.setenv("DOWNLOAD_ENABLED", "0")
    monkeypatch.setattr(
        download, "open_remote", lambda url: pytest.fail("сеть не должна вызываться")
    )
    base = tmp_path / "requests"
    target = base / "RU_TVER_01" / "CCI_Biomass_2019.tif"
    transform = Affine(0.0008888888888888889, 0.0, 32.9, 0.0, -0.0008888888888888889, 56.65)
    array = np.zeros((2, 20, 20), dtype=np.uint16)
    array[0] = 100
    array[1] = 10
    _write_tile(
        target,
        array,
        crs="EPSG:4326",
        transform=transform,
        dtype="uint16",
        descriptions=("AGB", "AGB_SD"),
        tags={"bbox": json.dumps(list(POLYGON.bounds))},
    )

    paths = clip.materialize_cci(base, "RU_TVER_01", POLYGON, [2019])

    assert paths == [target]


def test_materialize_cci_wraps_reads_in_gdal_timeout_env(tmp_path, monkeypatch):
    """GDAL-таймауты активны и на ``read(window=...)``, не только на open."""
    state: dict = {"active": False, "options": {}}
    real_env = rasterio.Env

    class _TrackingEnv:
        """Обёртка над реальным ``rasterio.Env``: помечает активность."""

        def __init__(self, **options):
            state["options"].update(options)
            self._inner = real_env(**options)

        def __enter__(self):
            self._inner.__enter__()
            state["active"] = True
            return self

        def __exit__(self, *args):
            state["active"] = False
            return self._inner.__exit__(*args)

    monkeypatch.setattr(clip.rasterio, "Env", _TrackingEnv)
    monkeypatch.setattr(
        download, "gdal_timeout_env", lambda: {"GDAL_HTTP_TIMEOUT": "9.5"}
    )

    class _FakeSrc:
        """Минимальный удалённый растр: проверяет Env в момент read."""

        crs = CRS.from_epsg(4326)
        transform = Affine(0.001, 0.0, 32.9, 0.0, -0.001, 56.7)
        height = 100
        width = 100
        shape = (100, 100)
        dtypes = ("uint16",)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, band=1, window=None):
            assert state["active"] is True, "GDAL Env не активен на read"
            return np.full(
                (int(window.height), int(window.width)), 100, dtype="uint16"
            )

        def window_transform(self, window):
            return self.transform

    monkeypatch.setattr(download, "open_remote", lambda url: _FakeSrc())

    base = tmp_path / "requests"
    paths = clip.materialize_cci(base, "RU_TVER_01", POLYGON, [2019])

    assert paths
    assert state["options"]["GDAL_HTTP_TIMEOUT"] == "9.5"


# ------------------------------- GFC -------------------------------


def test_materialize_gfc_schema_and_changes_compat(tmp_path, session, monkeypatch):
    """GFC: 3 канала в правильном порядке и чтение через ``changes.gfc_loss``."""
    transform = Affine(0.00025, 0.0, 32.9, 0.0, -0.00025, 56.65)
    shape = (240, 200)
    lossyear = np.zeros((1, *shape), dtype=np.uint8)
    lossyear[0, 125:135, 100:110] = 21
    tiles = {
        "treecover2000": np.full((1, *shape), 50, dtype=np.uint8),
        "lossyear": lossyear,
        "datamask": np.full((1, *shape), 1, dtype=np.uint8),
    }
    mapping = {}
    for role, array in tiles.items():
        path = _write_tile(
            tmp_path / f"gfc_{role}.tif", array,
            crs="EPSG:4326", transform=transform, dtype="uint8",
            descriptions=(role,),
        )
        href = download.build_hrefs("GFC_2025_V113", role, "60N_030E")[0]
        mapping[href] = path

    monkeypatch.setattr(download, "open_remote", lambda url: rasterio.open(mapping[url]))

    base = tmp_path / "requests"
    output = clip.materialize_gfc(
        base, "RU_TVER_01", POLYGON, session=session
    )
    assert output == base / "RU_TVER_01" / "GFC_2025_v1_13.tif"
    with rasterio.open(output) as src:
        assert src.count == 3
        assert src.descriptions == ("treecover2000", "lossyear", "datamask")
        assert src.dtypes == ("uint8", "uint8", "uint8")
        assert src.nodata is None

    result = gfc_loss(POLYGON, "RU_TVER_01", data_dir=base)
    assert result.status == "ok"
    assert result.loss_pixels > 0
    assert result.by_year_pixels[2021] > 0

    rows = repository.list_data_fragments(source_id="GFC_2025_V113", session=session)
    assert {row["role"] for row in rows} == {"treecover2000", "lossyear", "datamask"}


# ------------------------------- MODIS -------------------------------


def _sinusoidal_crs():
    return CRS.from_proj4(
        "+proj=sinu +lon_0=0 +x_0=0 +y_0=0 "
        "+a=6371007.181 +b=6371007.181 +units=m +no_defs"
    )


def test_materialize_modis_grid_and_changes_compat(tmp_path, session, monkeypatch):
    """MODIS: нативный sinusoidal-грид и сверка сеток в ``changes.modis_burn``."""
    crs = _sinusoidal_crs()
    transformer = Transformer.from_crs(
        CRS.from_epsg(4326), crs, always_xy=True
    )
    cx, cy = transformer.transform(32.93, 56.61)
    pixel = 463.3127165279167
    transform = Affine(pixel, 0.0, cx - 20 * pixel, 0.0, -pixel, cy + 20 * pixel)
    shape = (40, 40)

    burn = np.zeros((1, *shape), dtype=np.int16)
    burn[0, 15:25, 15:25] = 200
    uncertainty = np.full((1, *shape), 2, dtype=np.uint8)
    qa = np.full((1, *shape), 3, dtype=np.uint8)
    arrays = {
        "Burn_Date": (burn, "int16", -1.0),
        "Burn_Date_Uncertainty": (uncertainty, "uint8", None),
        "QA": (qa, "uint8", None),
    }

    item_id = "MCD64A1.A2021213.h20v03.061.2021309115600"
    assets: dict[str, dict[str, str]] = {}
    mapping = {}
    for asset, (array, dtype, nodata) in arrays.items():
        path = _write_tile(
            tmp_path / f"modis_{asset}.tif", array,
            crs=crs, transform=transform, dtype=dtype,
            descriptions=(None,), nodata=nodata,
        )
        href = f"https://modis.example/{item_id}_{asset}.tif"
        assets[asset] = {"href": href}
        mapping[href] = path

    monkeypatch.setattr(
        download,
        "search_modis_items",
        lambda bbox, start, end, limit=100: [{"id": item_id, "assets": assets}],
    )
    monkeypatch.setattr(
        download,
        "sign_modis",
        lambda href: href + "?sv=SECRET&sig=SIGNATURE",
    )
    monkeypatch.setattr(
        download,
        "open_remote",
        lambda url: rasterio.open(mapping[url.split("?")[0]]),
    )

    base = tmp_path / "requests"
    paths = clip.materialize_modis(
        base, "RU_MORDOVIA_03", POLYGON, "2021-01-01", "2021-12-31", session=session
    )
    assert len(paths) == 3
    modis_dir = base / "RU_MORDOVIA_03" / "MODIS"
    assert (modis_dir / f"{item_id}_Burn_Date.tif").is_file()
    with rasterio.open(modis_dir / f"{item_id}_Burn_Date.tif") as src:
        assert src.crs == crs
        assert src.nodata == -1.0
        assert src.tags()["item_id"] == item_id
        # Подписанный URL не персистится: в тегах исходный href без query.
        assert src.tags()["source_url"] == assets["Burn_Date"]["href"]

    result = modis_burn(POLYGON, "RU_MORDOVIA_03", data_dir=base)
    assert result.status == "ok"
    assert result.burned_pixel_centers_in_aoi > 0
    assert result.source_items == [item_id]

    rows = repository.list_data_fragments(source_id="MODIS_MCD64A1_061", session=session)
    assert {row["role"] for row in rows} == {
        "Burn_Date",
        "Burn_Date_Uncertainty",
        "QA",
    }
    assert all(row["crs"] == "MODIS sinusoidal" for row in rows)
    # В БД (data_fragment) остаётся исходный URL, без SAS-подписи.
    assert all("?" not in row["url"] for row in rows)
    assert all("SECRET" not in row["url"] for row in rows)


def test_materialize_modis_limits_items(tmp_path, monkeypatch, caplog):
    """``max_items`` обрезает айтемы MODIS и пишет предупреждение."""
    items = [
        {
            "id": f"MCD64A1.A2021{index}.h20v03.061",
            "assets": {
                asset: {"href": f"https://modis.example/{index}_{asset}.tif"}
                for asset in download.MODIS_ASSETS
            },
        }
        for index in (1, 2)
    ]
    monkeypatch.setattr(
        download, "search_modis_items", lambda bbox, start, end, limit=100: items
    )

    def fake_read(item_id, asset, base_href, tile_key, bbox, reference):
        return (
            np.zeros((1, 2, 2), dtype=np.int16),
            Affine.identity(),
            "EPSG:4326",
            "int16",
            reference or {},
            base_href,
        )

    monkeypatch.setattr(clip, "_read_modis_asset", fake_read)
    monkeypatch.setattr(clip, "_write_raster", lambda *args, **kwargs: None)

    with caplog.at_level(logging.WARNING):
        paths = clip.materialize_modis(
            tmp_path,
            "AOI",
            POLYGON,
            "2021-01-01",
            "2021-12-31",
            max_items=1,
        )

    assert len(paths) == len(download.MODIS_ASSETS)
    assert all("A20211" in path.name for path in paths)
    assert any("лимит" in record.getMessage() for record in caplog.records)


def _write_existing_modis(
    base,
    item_id="MCD64A1.A2021213.h20v03.061.2021309115600",
    *,
    roles=download.MODIS_ASSETS,
):
    """Готовые файлы MODIS для проверок cache-first."""
    folder = base / "RU_TVER_01" / clip.MODIS_DIRNAME
    paths: list = []
    for role in roles:
        path = folder / f"{item_id}_{role}.tif"
        _write_tile(
            path,
            np.zeros((1, 10, 10), dtype=np.int16),
            crs="EPSG:4326",
            transform=Affine(0.01, 0.0, 32.9, 0.0, -0.01, 56.7),
            dtype="int16",
            descriptions=(None,),
            nodata=-1.0,
            tags={
                "source_url": f"https://modis.example/{role}.tif",
                "bbox": json.dumps(list(POLYGON.bounds)),
            },
        )
        paths.append(path)
    return paths


def test_materialize_modis_reuses_existing_without_network(tmp_path, monkeypatch):
    """Cache-first MODIS: готовые файлы переиспользуются при DOWNLOAD_ENABLED=0."""
    monkeypatch.setenv("DOWNLOAD_ENABLED", "0")
    monkeypatch.setattr(
        download,
        "search_modis_items",
        lambda *args, **kwargs: pytest.fail("сеть не должна вызываться"),
    )
    base = tmp_path / "requests"
    files = _write_existing_modis(base)

    paths = clip.existing_modis_paths(base, "RU_TVER_01")
    assert set(paths) == set(files)

    result = clip.materialize_modis(
        base, "RU_TVER_01", POLYGON, "2021-01-01", "2021-12-31"
    )

    assert set(result) == set(files)


def test_materialize_modis_reuses_existing_with_download_enabled(tmp_path, monkeypatch):
    """Cache-first MODIS работает и при DOWNLOAD_ENABLED=1: сеть не нужна."""
    monkeypatch.setenv("DOWNLOAD_ENABLED", "1")
    monkeypatch.setattr(
        download,
        "search_modis_items",
        lambda *args, **kwargs: pytest.fail("сеть не должна вызываться"),
    )
    base = tmp_path / "requests"
    files = _write_existing_modis(base)

    result = clip.materialize_modis(
        base, "RU_TVER_01", POLYGON, "2021-01-01", "2021-12-31"
    )

    assert set(result) == set(files)


def test_existing_modis_paths_require_all_assets(tmp_path):
    """Неполный кэш MODIS не считается готовым и уходит в сеть."""
    base = tmp_path / "requests"
    _write_existing_modis(base, roles=("Burn_Date",))

    assert clip.existing_modis_paths(
        base, "RU_TVER_01", date_start="2021-01-01", date_end="2021-12-31"
    ) == []


def test_materialize_modis_partial_cache_downloads_missing(tmp_path, monkeypatch):
    """Если в кэше нет QA/Uncertainty, расчёт идёт в сеть и дополняет айтем."""
    monkeypatch.setenv("DOWNLOAD_ENABLED", "1")
    base = tmp_path / "requests"
    item_id = "MCD64A1.A2021213.h20v03.061.2021309115600"
    _write_existing_modis(base, roles=("Burn_Date",))
    assets = {
        asset: {"href": f"https://modis.example/{item_id}_{asset}.tif"}
        for asset in download.MODIS_ASSETS
    }
    searched: list[str] = []
    monkeypatch.setattr(
        download,
        "search_modis_items",
        lambda *args, **kwargs: searched.append("search") or [{"id": item_id, "assets": assets}],
    )
    read_assets: list[str] = []

    def fake_read(item_id_, asset, base_href, tile_key, bbox, reference):
        read_assets.append(asset)
        return (
            np.zeros((1, 2, 2), dtype=np.int16),
            Affine.identity(),
            "EPSG:4326",
            "int16",
            reference or {},
            base_href,
        )

    monkeypatch.setattr(clip, "_read_modis_asset", fake_read)
    monkeypatch.setattr(clip, "_write_raster", lambda *args, **kwargs: None)

    paths = clip.materialize_modis(
        base, "RU_TVER_01", POLYGON, "2021-01-01", "2021-12-31"
    )

    assert searched
    assert set(read_assets) == {"Burn_Date_Uncertainty", "QA"}
    assert len(paths) == len(download.MODIS_ASSETS)


def test_materialize_modis_skips_unsafe_item_id(tmp_path, monkeypatch):
    """id из удалённого STAC с разделителями пути не пишется на диск."""
    monkeypatch.setenv("DOWNLOAD_ENABLED", "1")
    monkeypatch.setattr(
        download,
        "search_modis_items",
        lambda *args, **kwargs: [{"id": "../../escaped", "assets": {}}],
    )
    monkeypatch.setattr(
        clip, "_read_modis_asset", lambda *args, **kwargs: pytest.fail("не должно читаться")
    )

    paths = clip.materialize_modis(
        tmp_path / "requests", "RU_TVER_01", POLYGON, "2021-01-01", "2021-12-31"
    )

    assert paths == []
    assert not (tmp_path / "escaped_Burn_Date.tif").exists()


def test_existing_modis_paths_filters_by_date_window(tmp_path):
    """Кэш MODIS за другой период не возвращается."""
    base = tmp_path / "requests"
    _write_existing_modis(base)

    assert clip.existing_modis_paths(
        base, "RU_TVER_01", date_start="2021-01-01", date_end="2021-12-31"
    )
    assert clip.existing_modis_paths(
        base, "RU_TVER_01", date_start="2022-01-01", date_end="2022-12-31"
    ) == []


def test_materialize_modis_all_sources_404_raises_tile_not_found(
    tmp_path, monkeypatch
):
    """Все источники ассета MODIS дают 404 -> ``TileNotFound``."""
    item_id = "MCD64A1.A2021213.h20v03.061.2021309115600"
    assets = {
        asset: {"href": f"https://modis.example/{item_id}_{asset}.tif"}
        for asset in download.MODIS_ASSETS
    }
    monkeypatch.setattr(
        download,
        "search_modis_items",
        lambda bbox, start, end, limit=100: [{"id": item_id, "assets": assets}],
    )
    monkeypatch.setattr(download, "sign_modis", lambda href: href)

    def not_found(url):
        raise download.TileNotFound(f"ресурс не найден (HTTP 404): {url}")

    monkeypatch.setattr(download, "open_remote", not_found)

    with pytest.raises(download.TileNotFound) as excinfo:
        clip.materialize_modis(
            tmp_path, "AOI", POLYGON, "2021-01-01", "2021-12-31"
        )

    assert "MODIS" in str(excinfo.value)


def test_request_hash_includes_product_versions():
    """Версия продукта входит в ``request_hash``: bump меняет хеш."""
    bbox = (32.9, 56.6, 33.0, 56.7)
    base_extra = {"years": [2019]}
    first = clip._request_hash(
        "CCI_V7", "N60E030", "AGB", bbox,
        {**base_extra, "version": clip.CCI_VERSION},
    )
    same = clip._request_hash(
        "CCI_V7", "N60E030", "AGB", bbox,
        {**base_extra, "version": clip.CCI_VERSION},
    )
    bumped = clip._request_hash(
        "CCI_V7", "N60E030", "AGB", bbox,
        {**base_extra, "version": "9.9"},
    )
    assert first == same
    assert first != bumped

# ---------------------- мозаика нескольких тайлов (E3) ----------------------


def _cci_tile_arrays(agb: int, sd: int) -> dict[str, np.ndarray]:
    """Синтетические каналы CCI одного тайла."""
    return {
        "AGB": np.full((1, 10, 10), agb, dtype=np.uint16),
        "AGB_SD": np.full((1, 10, 10), sd, dtype=np.uint16),
    }


def _gfc_tile_arrays(
    treecover: int, loss_row: int, loss_col: int, loss_code: int
) -> dict[str, np.ndarray]:
    """Синтетические каналы GFC одного тайла с одним пикселем потери."""
    lossyear = np.zeros((1, 10, 10), dtype=np.uint8)
    lossyear[0, loss_row, loss_col] = loss_code
    return {
        "treecover2000": np.full((1, 10, 10), treecover, dtype=np.uint8),
        "lossyear": lossyear,
        "datamask": np.full((1, 10, 10), 1, dtype=np.uint8),
    }


def _tile_transform(west: float) -> Affine:
    """Преобразование 10×10 тайла 1° (северная кромка 60°)."""
    return Affine(1.0, 0.0, west, 0.0, -1.0, 60.0)


def test_materialize_cci_multitile_mosaic(tmp_path, session, monkeypatch):
    """Полигон через 2 тайла CCI даёт один файл со сшитыми значениями."""
    from shapely.geometry import box

    polygon = box(39.4, 54.9, 40.6, 55.6)
    mapping: dict[str, object] = {}
    for key, west, agb, sd in (
        ("N60E030", 30.0, 100, 10),
        ("N60E040", 40.0, 200, 20),
    ):
        for role, array in _cci_tile_arrays(agb, sd).items():
            href = download.build_hrefs(
                "CCI_V7", role, key, years=[2019]
            )[0]
            mapping[href] = _write_tile(
                tmp_path / f"{key}_{role}.tif",
                array,
                crs="EPSG:4326",
                transform=_tile_transform(west),
                dtype="uint16",
                descriptions=(role,),
            )
    monkeypatch.setattr(
        download, "open_remote", lambda url: rasterio.open(mapping[url])
    )

    base = tmp_path / "requests"
    paths = clip.materialize_cci(base, "RECT_TEST", polygon, [2019], session=session)

    output = base / "RECT_TEST" / "CCI_Biomass_2019.tif"
    assert paths == [output]
    with rasterio.open(output) as src:
        assert src.count == 2
        assert src.descriptions == ("AGB", "AGB_SD")
        band1_urls = src.tags(1)["source_urls"]
        for key in ("N60E030", "N60E040"):
            assert download.build_hrefs("CCI_V7", "AGB", key, years=[2019])[0] in band1_urls
        assert np.array_equal(
            src.read(1),
            np.array([[100, 200], [100, 200]], dtype=np.uint16),
        )

    # Совместимость с потребителем: stock читает сшитый файл.
    stock = read_cci_year("RECT_TEST", 2019, polygon=polygon, data_dir=base)
    assert stock.agb_t_ha == pytest.approx(150.0)

    # Провенанс: в data_fragment реальные URL обоих тайлов.
    rows = repository.list_data_fragments(source_id="CCI_V7", session=session)
    urls = {row["url"] for row in rows}
    for key in ("N60E030", "N60E040"):
        assert download.build_hrefs("CCI_V7", "AGB", key, years=[2019])[0] in urls


def test_materialize_cci_multitile_cache_first(tmp_path, session, monkeypatch):
    """Повторный вызов мозаики CCI не ходит в сеть (cache-first)."""
    from shapely.geometry import box

    polygon = box(39.4, 54.9, 40.6, 55.6)
    mapping: dict[str, object] = {}
    for key, west, agb, sd in (
        ("N60E030", 30.0, 100, 10),
        ("N60E040", 40.0, 200, 20),
    ):
        for role, array in _cci_tile_arrays(agb, sd).items():
            href = download.build_hrefs("CCI_V7", role, key, years=[2019])[0]
            mapping[href] = _write_tile(
                tmp_path / f"{key}_{role}.tif",
                array,
                crs="EPSG:4326",
                transform=_tile_transform(west),
                dtype="uint16",
                descriptions=(role,),
            )
    monkeypatch.setattr(
        download, "open_remote", lambda url: rasterio.open(mapping[url])
    )
    base = tmp_path / "requests"
    clip.materialize_cci(base, "RECT_TEST", polygon, [2019], session=session)

    monkeypatch.setenv("DOWNLOAD_ENABLED", "0")
    monkeypatch.setattr(
        download, "open_remote", lambda url: pytest.fail("сеть не должна вызываться")
    )
    paths = clip.materialize_cci(base, "RECT_TEST", polygon, [2019], session=session)

    assert paths == [base / "RECT_TEST" / "CCI_Biomass_2019.tif"]


def test_materialize_cci_multitile_tile_failure_raises(tmp_path, session, monkeypatch):
    """Сбой одного тайла CCI — ошибка (CCI обязателен), не частичный файл."""
    from shapely.geometry import box

    polygon = box(39.4, 54.9, 40.6, 55.6)
    mapping: dict[str, object] = {}
    broken = download.build_hrefs("CCI_V7", "AGB", "N60E040", years=[2019])[0]
    for key, west, agb, sd in (
        ("N60E030", 30.0, 100, 10),
        ("N60E040", 40.0, 200, 20),
    ):
        for role, array in _cci_tile_arrays(agb, sd).items():
            href = download.build_hrefs("CCI_V7", role, key, years=[2019])[0]
            mapping[href] = _write_tile(
                tmp_path / f"{key}_{role}.tif",
                array,
                crs="EPSG:4326",
                transform=_tile_transform(west),
                dtype="uint16",
                descriptions=(role,),
            )

    broken_name = broken.rsplit("/", 1)[-1]

    def fake_open(url):
        if url.rsplit("/", 1)[-1] == broken_name:
            raise download.DownloadError("тайл недоступен")
        return rasterio.open(mapping[url])

    monkeypatch.setattr(download, "open_remote", fake_open)

    with pytest.raises(download.DownloadError):
        clip.materialize_cci(
            tmp_path / "requests", "RECT_TEST", polygon, [2019], session=session
        )
    assert not (tmp_path / "requests" / "RECT_TEST" / "CCI_Biomass_2019.tif").exists()


def test_materialize_gfc_multitile_mosaic(tmp_path, session, monkeypatch):
    """Полигон через 2 тайла GFC даёт один 3-канальный файл для ``gfc_loss``."""
    from shapely.geometry import box

    polygon = box(39.4, 54.9, 40.6, 55.6)
    mapping: dict[str, object] = {}
    for key, west, treecover, loss_code in (
        ("60N_030E", 30.0, 50, 21),
        ("60N_040E", 40.0, 60, 22),
    ):
        # Пиксель потери — крайний у границы 40°, центр в полигоне.
        col = 9 if west == 30.0 else 0
        arrays = _gfc_tile_arrays(treecover, 4, col, loss_code)
        for role, array in arrays.items():
            href = download.build_hrefs("GFC_2025_V113", role, key)[0]
            mapping[href] = _write_tile(
                tmp_path / f"{key}_{role}.tif",
                array,
                crs="EPSG:4326",
                transform=_tile_transform(west),
                dtype="uint8",
                descriptions=(role,),
            )
    monkeypatch.setattr(
        download, "open_remote", lambda url: rasterio.open(mapping[url])
    )

    base = tmp_path / "requests"
    output = clip.materialize_gfc(base, "RECT_TEST", polygon, session=session)

    assert output == base / "RECT_TEST" / clip.GFC_FILENAME
    with rasterio.open(output) as src:
        assert src.count == 3
        assert src.descriptions == ("treecover2000", "lossyear", "datamask")
        band2_urls = src.tags(2)["source_urls"]
        for key in ("60N_030E", "60N_040E"):
            assert download.build_hrefs("GFC_2025_V113", "lossyear", key)[0] in band2_urls

    result = gfc_loss(polygon, "RECT_TEST", data_dir=base)
    assert result.status == "ok"
    assert result.loss_pixels == 2
    assert result.by_year_pixels[2021] == 1
    assert result.by_year_pixels[2022] == 1

    rows = repository.list_data_fragments(source_id="GFC_2025_V113", session=session)
    urls = {row["url"] for row in rows}
    for key in ("60N_030E", "60N_040E"):
        assert download.build_hrefs("GFC_2025_V113", "lossyear", key)[0] in urls


def test_materialize_gfc_multitile_tile_failure_keeps_others(
    tmp_path, session, monkeypatch
):
    """404 одного тайла GFC — warning, остальные тайлы склеиваются."""
    from shapely.geometry import box

    polygon = box(39.4, 54.9, 40.6, 55.6)
    mapping: dict[str, object] = {}
    broken = download.build_hrefs("GFC_2025_V113", "lossyear", "60N_040E")[0]
    for key, west, treecover, loss_code in (
        ("60N_030E", 30.0, 50, 21),
        ("60N_040E", 40.0, 60, 22),
    ):
        col = 9 if west == 30.0 else 0
        for role, array in _gfc_tile_arrays(treecover, 4, col, loss_code).items():
            href = download.build_hrefs("GFC_2025_V113", role, key)[0]
            mapping[href] = _write_tile(
                tmp_path / f"{key}_{role}.tif",
                array,
                crs="EPSG:4326",
                transform=_tile_transform(west),
                dtype="uint8",
                descriptions=(role,),
            )

    def fake_open(url):
        if url == broken:
            raise download.TileNotFound(
                f"ресурс не найден (HTTP 404): {url}"
            )
        return rasterio.open(mapping[url])

    monkeypatch.setattr(download, "open_remote", fake_open)

    path = clip.materialize_gfc(
        tmp_path / "requests", "RECT_TEST", polygon, session=session
    )
    assert path.is_file()
    assert clip._tile_keys_tag(path) == ["60N_030E"]
    with rasterio.open(path) as src:
        assert src.count == 3
        # Живой тайл 030E остался в мозаике, 040E пропущен.
        assert (
            download.build_hrefs("GFC_2025_V113", "lossyear", "60N_030E")[0]
            in src.tags(2)["source_urls"]
        )


def test_materialize_cci_rebuilds_for_different_polygon(tmp_path, monkeypatch):
    """Кэш CCI сверяет bbox: другой полигон в том же каталоге пересчитывается."""
    transform = Affine(0.0008888888888888889, 0.0, 32.9, 0.0, -0.0008888888888888889, 56.65)
    shape = (60, 60)
    agb_path = _write_tile(
        tmp_path / "agb.tif",
        np.full((1, *shape), 100, dtype=np.uint16),
        crs="EPSG:4326", transform=transform, dtype="uint16", descriptions=("AGB",),
    )
    sd_path = _write_tile(
        tmp_path / "sd.tif",
        np.full((1, *shape), 10, dtype=np.uint16),
        crs="EPSG:4326", transform=transform, dtype="uint16", descriptions=("AGB_SD",),
    )
    href_agb = download.build_hrefs("CCI_V7", "AGB", "N60E030", years=[2019])[0]
    href_sd = download.build_hrefs("CCI_V7", "AGB_SD", "N60E030", years=[2019])[0]
    mapping = {href_agb: agb_path, href_sd: sd_path}
    opened: list[str] = []

    def fake_open(url):
        opened.append(url)
        return rasterio.open(mapping[url])

    monkeypatch.setattr(download, "open_remote", fake_open)
    first = box(32.92, 56.60, 32.93, 56.61)
    second = box(32.94, 56.61, 32.95, 56.62)

    clip.materialize_cci(tmp_path / "base", "AOI", first, [2019])
    paths = clip.materialize_cci(tmp_path / "base", "AOI", second, [2019])

    assert len(opened) == 4
    assert clip._bbox_tag(paths[0]) == pytest.approx(list(second.bounds))


def test_materialize_cci_accepts_multipolygon_without_dateline(
    tmp_path, monkeypatch
):
    """Легитимный MultiPolygon без дата-линии не считается дата-линией."""
    geometry = MultiPolygon(
        [box(30.0, 50.0, 31.0, 51.0), box(40.0, 50.0, 41.0, 51.0)]
    )
    seen: dict = {}

    def fake_one(base, aoi_key, bbox, years, *, session, tile_key):
        seen["tile_key"] = tile_key
        return []

    monkeypatch.setattr(clip, "_materialize_cci_one", fake_one)
    paths = clip.materialize_cci(
        tmp_path, "AOI", geometry, [2019], tile_keys=["N60E030"]
    )

    assert paths == []
    assert seen["tile_key"] == "N60E030"


def test_materialize_cci_rejects_dateline_without_split(tmp_path):
    """Прямой вызов clip с дата-линией не должен строить bbox на 340°."""
    polygon = Polygon(
        [[170.0, 60.0], [-170.0, 60.0], [-170.0, 70.0], [170.0, 70.0]]
    )
    with pytest.raises(ValueError, match="±180"):
        clip.materialize_cci(tmp_path, "AOI", polygon, [2019])


def test_materialize_gfc_keeps_successful_tiles(tmp_path, monkeypatch):
    """Сбой одного тайла GFC не отменяет мозаику остальных."""
    def fake_one(base, key, bbox, *, session, tile_key):
        if tile_key == "60N_040E":
            raise download.DownloadError("тайл недоступен")
        path = base / tile_key / "gfc.tif"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"tile")
        return path

    seen: dict = {}

    def fake_merge(paths, final, aoi_key, tile_keys, bbox):
        seen["tile_keys"] = tile_keys
        final.parent.mkdir(parents=True, exist_ok=True)
        final.write_bytes(b"merged")
        return final

    monkeypatch.setattr(clip, "_materialize_gfc_one", fake_one)
    monkeypatch.setattr(clip, "_merge_gfc", fake_merge)

    path = clip._materialize_gfc_multi(
        tmp_path,
        "AOI",
        (30.0, 50.0, 40.0, 60.0),
        session=None,
        tile_keys=["60N_030E", "60N_040E"],
    )
    assert path.is_file()
    assert seen["tile_keys"] == ["60N_030E"]

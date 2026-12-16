"""Тесты сетевого фундамента E2a без реальной сети.

Проверяются шаблоны URL, подпись MODIS с кэшем/обновлением по ``msft:expiry``
и запрет сетевых вызовов при ``DOWNLOAD_ENABLED=0``.
"""

from __future__ import annotations

import time
from urllib.parse import urljoin

import pytest

from app.core import download, settings


@pytest.fixture(autouse=True)
def _clean_sign_cache():
    """Каждый тест видит пустой кэш подписей."""
    download._reset_sign_cache()
    yield
    download._reset_sign_cache()


@pytest.fixture(autouse=True)
def _network_opt_in(monkeypatch):
    """Сетевые тесты включают загрузку явно: по умолчанию она выключена."""
    monkeypatch.setenv("DOWNLOAD_ENABLED", "1")
    monkeypatch.setenv("CCI_LICENSE_ACCEPTED", "1")


def test_build_hrefs_cci():
    """CCI: по URL на год, роль входит в имя файла."""
    hrefs = download.build_hrefs("CCI_V7", "AGB", "N60E030", years=[2019, 2020])
    assert hrefs == [
        "https://dap.ceda.ac.uk/neodc/esacci/biomass/data/agb/maps/v7.0/"
        "geotiff/2019/N60E030_ESACCI-BIOMASS-L4-AGB-MERGED-100m-2019-fv7.0.tif",
        "https://dap.ceda.ac.uk/neodc/esacci/biomass/data/agb/maps/v7.0/"
        "geotiff/2020/N60E030_ESACCI-BIOMASS-L4-AGB-MERGED-100m-2020-fv7.0.tif",
    ]


def test_build_hrefs_gfc():
    """GFC: один URL на роль и тайл."""
    href = download.build_hrefs("GFC_2025_V113", "lossyear", "60N_030E")[0]
    assert href == (
        "https://storage.googleapis.com/earthenginepartners-hansen/GFC-2025-v1.13/"
        "Hansen_GFC-2025-v1.13_lossyear_60N_030E.tif"
    )


def test_build_hrefs_modis_from_item_id():
    """MODIS: URL собирается из id айтема (дата, тайл, prodtime)."""
    item_id = "MCD64A1.A2021213.h20v03.061.2021309115600"
    href = download.build_hrefs(
        "MODIS_MCD64A1_061", "Burn_Date", "h20v03", dates=[item_id]
    )[0]
    assert href == (
        "https://modiseuwest.blob.core.windows.net/modis-061-cogs/"
        "MCD64A1/20/03/2021213/"
        "MCD64A1.A2021213.h20v03.061.2021309115600_Burn_Date.tif"
    )


def test_build_hrefs_rejects_unknown_source():
    with pytest.raises(ValueError):
        download.build_hrefs("NOPE", "AGB", "N60E030", years=[2019])


class _FakeResponse:
    """Минимальная заглушка httpx.Response для тестов подписи."""

    def __init__(self, status_code: int, payload: dict | None = None) -> None:
        self.status_code = status_code
        self._payload = payload or {}

    def json(self) -> dict:
        return self._payload


def test_sign_modis_caches_and_refreshes_on_expiry(monkeypatch):
    """Подпись кэшируется; при истечении ``msft:expiry`` берётся новая."""
    calls: list[str] = []

    def fake_get(url, params, timeout, follow_redirects):
        calls.append(params["href"])
        # Срок подписи в будущем: кэш должен её переиспользовать.
        signed = (
            "https://blob.example/x.tif?sv=1&sig=abc&"
            "msft:expiry=2099-01-01T00%3A00%3A00Z"
        )
        return _FakeResponse(200, {"href": signed})

    monkeypatch.setattr(download.httpx, "get", fake_get)
    unsigned = "https://blob.example/x.tif"

    first = download.sign_modis(unsigned)
    second = download.sign_modis(unsigned)
    assert first == second
    assert len(calls) == 1

    # Искусственно состариваем кэш — подпись обновляется повторным запросом.
    download._SIGN_CACHE[unsigned] = (first, time.time() - 10)
    third = download.sign_modis(unsigned)
    assert third == first
    assert len(calls) == 2


def test_sign_modis_maps_forbidden_to_license(monkeypatch):
    """HTTP 403 при подписи -> ``LicenseNotAccepted``."""
    monkeypatch.setattr(
        download.httpx, "get", lambda *a, **k: _FakeResponse(403)
    )
    with pytest.raises(download.LicenseNotAccepted):
        download.sign_modis("https://blob.example/x.tif")


def test_gdal_timeout_env_from_settings(monkeypatch):
    """Публичный helper отдаёт GDAL-опции из ``DOWNLOAD_TIMEOUT``."""
    monkeypatch.setenv("DOWNLOAD_TIMEOUT", "7.5")
    options = download.gdal_timeout_env()

    assert options["GDAL_HTTP_TIMEOUT"] == "7.5"
    assert options["GDAL_HTTP_CONNECTTIMEOUT"] == "7.5"
    assert options["CPL_VSIL_CURL_USE_HEAD"] == "NO"


def test_check_status_404_raises_tile_not_found():
    """HTTP 404 -> ``TileNotFound`` (подкласс ``DownloadError``)."""
    with pytest.raises(download.TileNotFound):
        download._check_status(404, "https://blob.example/missing.tif")
    assert issubclass(download.TileNotFound, download.DownloadError)


def test_open_remote_applies_gdal_timeouts(monkeypatch):
    """``open_remote`` ограничивает таймауты GDAL значениями из окружения."""
    monkeypatch.setenv("DOWNLOAD_TIMEOUT", "12.5")
    captured: dict[str, str] = {}

    class _FakeEnv:
        def __init__(self, **options):
            captured.update(options)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(download.rasterio, "Env", _FakeEnv)
    monkeypatch.setattr(download.rasterio, "open", lambda vsi: object())

    download.open_remote("https://blob.example/x.tif")

    assert captured["GDAL_HTTP_TIMEOUT"] == "12.5"
    assert captured["GDAL_HTTP_CONNECTTIMEOUT"] == "12.5"
    assert captured["CPL_VSIL_CURL_USE_HEAD"] == "NO"


def test_open_remote_retries_transient_format_error(monkeypatch):
    """Не-404 сбой открытия COG повторяется один раз (CEDA 500/HTML)."""
    monkeypatch.setenv("DOWNLOAD_ENABLED", "1")
    calls = {"n": 0}

    class _FakeEnv:
        def __init__(self, **options):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    opened = object()

    def fake_open(vsi):
        calls["n"] += 1
        if calls["n"] == 1:
            raise download.rasterio.errors.RasterioIOError(
                "not recognized as being in a supported file format"
            )
        return opened

    monkeypatch.setattr(download.rasterio, "Env", _FakeEnv)
    monkeypatch.setattr(download.rasterio, "open", fake_open)
    monkeypatch.setattr(download.time, "sleep", lambda seconds: None)

    assert download.open_remote("https://blob.example/x.tif") is opened
    assert calls["n"] == 2


def test_open_remote_retries_with_exponential_backoff(monkeypatch):
    """5xx/сетевые сбои повторяются с растущей паузой; 404 — сразу."""
    monkeypatch.setenv("DOWNLOAD_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("DOWNLOAD_RETRY_DELAY", "0.5")
    sleeps: list[float] = []
    calls = {"n": 0}

    class _FakeEnv:
        def __init__(self, **options):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_open(vsi):
        calls["n"] += 1
        raise download.rasterio.errors.RasterioIOError(
            "HTTP response code: 503"
        )

    monkeypatch.setattr(download.rasterio, "Env", _FakeEnv)
    monkeypatch.setattr(download.rasterio, "open", fake_open)
    monkeypatch.setattr(download.time, "sleep", sleeps.append)

    with pytest.raises(download.DownloadError, match="503"):
        download.open_remote("https://blob.example/flaky.tif")
    assert calls["n"] == 3
    assert sleeps == [0.5, 1.0]

    calls["n"] = 0
    sleeps.clear()

    def fake_404(vsi):
        calls["n"] += 1
        raise download.rasterio.errors.RasterioIOError(
            "HTTP response code: 404"
        )

    monkeypatch.setattr(download.rasterio, "open", fake_404)
    with pytest.raises(download.TileNotFound):
        download.open_remote("https://blob.example/missing.tif")
    assert calls["n"] == 1
    assert sleeps == []


@pytest.mark.parametrize("status", [401, 403])
def test_open_remote_maps_auth_errors_to_license_without_retry(
    monkeypatch, status: int
) -> None:
    """HTTP 401/403 — LicenseNotAccepted сразу, без повторов и пауз."""
    monkeypatch.setenv("DOWNLOAD_MAX_ATTEMPTS", "3")
    calls = {"n": 0}

    class _FakeEnv:
        def __init__(self, **options):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_open(vsi):
        calls["n"] += 1
        raise download.rasterio.errors.RasterioIOError(
            f"HTTP response code: {status}"
        )

    monkeypatch.setattr(download.rasterio, "Env", _FakeEnv)
    monkeypatch.setattr(download.rasterio, "open", fake_open)
    monkeypatch.setattr(
        download.time, "sleep", lambda seconds: pytest.fail("не спать")
    )

    with pytest.raises(download.LicenseNotAccepted, match=str(status)):
        download.open_remote("https://blob.example/secret.tif")
    assert calls["n"] == 1


@pytest.mark.parametrize("status", [400, 410, 416])
def test_open_remote_does_not_retry_permanent_4xx(
    monkeypatch, status: int
) -> None:
    """Постоянные 4xx (кроме 404/408/429) не повторяются."""
    monkeypatch.setenv("DOWNLOAD_MAX_ATTEMPTS", "3")
    calls = {"n": 0}

    class _FakeEnv:
        def __init__(self, **options):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_open(vsi):
        calls["n"] += 1
        raise download.rasterio.errors.RasterioIOError(
            f"HTTP response code: {status}"
        )

    monkeypatch.setattr(download.rasterio, "Env", _FakeEnv)
    monkeypatch.setattr(download.rasterio, "open", fake_open)
    monkeypatch.setattr(
        download.time, "sleep", lambda seconds: pytest.fail("не спать")
    )

    with pytest.raises(download.PermanentDownloadError, match=str(status)):
        download.open_remote("https://blob.example/bad.tif")
    assert calls["n"] == 1


def test_http_status_parser_handles_gdal_text() -> None:
    assert download._http_status_from_error("HTTP response code: 503") == 503
    assert download._http_status_from_error("HTTP/1.1 403 Forbidden") == 403
    assert download._http_status_from_error("not recognized as format") is None


def test_network_disabled_raises_without_http(monkeypatch):
    """При DOWNLOAD_ENABLED=0 сеть не вызывается, поднимается DownloadError."""
    monkeypatch.setenv("DOWNLOAD_ENABLED", "0")

    def boom(*args, **kwargs):
        raise AssertionError("сетевой вызов при отключённой сети")

    monkeypatch.setattr(download.httpx, "get", boom)
    monkeypatch.setattr(download.httpx, "post", boom)

    with pytest.raises(download.DownloadError, match="сеть отключена"):
        download.sign_modis("https://blob.example/x.tif")
    with pytest.raises(download.DownloadError, match="сеть отключена"):
        download.open_remote("https://blob.example/x.tif")
    with pytest.raises(download.DownloadError, match="сеть отключена"):
        download.search_modis_items((32.9, 56.6, 33.0, 56.7), "2021-01-01", "2021-12-31")


def test_settings_defaults_and_flags(monkeypatch):
    """Флаги читаются из env каждый раз; значения по умолчанию совпадают."""
    monkeypatch.delenv("DOWNLOAD_ENABLED", raising=False)
    monkeypatch.delenv("CCI_LICENSE_ACCEPTED", raising=False)
    assert settings.download_enabled() is False
    assert settings.cci_license_accepted() is False

    monkeypatch.setenv("DOWNLOAD_ENABLED", "0")
    monkeypatch.setenv("CCI_LICENSE_ACCEPTED", "false")
    assert settings.download_enabled() is False
    assert settings.cci_license_accepted() is False

    monkeypatch.setenv("DOWNLOAD_TIMEOUT", "12.5")
    assert settings.download_timeout() == 12.5
    monkeypatch.setenv("DOWNLOAD_TIMEOUT", "bad")
    assert settings.download_timeout() == settings.DEFAULT_DOWNLOAD_TIMEOUT

def test_href_candidates_include_mirrors(monkeypatch):
    """Зеркала из env идут после основного URL, порядок сохраняется."""
    monkeypatch.setenv(
        "CCI_URL_MIRRORS",
        "https://a.example/{year}/{tile}_{role}.tif,"
        "https://b.example/{year}/{tile}_{role}.tif",
    )
    candidates = download.href_candidates(
        "CCI_V7", "AGB", "N60E030", years=[2019]
    )
    assert candidates == [
        [
            "https://dap.ceda.ac.uk/neodc/esacci/biomass/data/agb/maps/v7.0/"
            "geotiff/2019/N60E030_ESACCI-BIOMASS-L4-AGB-MERGED-100m-2019-fv7.0.tif",
            "https://data.ceda.ac.uk/neodc/esacci/biomass/data/agb/maps/v7.0/"
            "geotiff/2019/N60E030_ESACCI-BIOMASS-L4-AGB-MERGED-100m-2019-fv7.0.tif",
            "https://a.example/2019/N60E030_AGB.tif",
            "https://b.example/2019/N60E030_AGB.tif",
        ]
    ]


def test_search_modis_items_falls_back_to_next_stac(monkeypatch):
    """Сбой первой STAC-точки переключает поиск на следующую."""
    monkeypatch.setenv(
        "MODIS_STAC_URLS",
        "https://bad.example/search,https://good.example/search",
    )
    # Изолируем custom-провайдера, чтобы не ходить в публичный PC.
    monkeypatch.setenv("MODIS_PROVIDER_ORDER", "custom")
    calls: list[str] = []

    def fake_post(url, json, timeout, follow_redirects):
        calls.append(url)
        if "bad.example" in url:
            return _FakeResponse(500)
        return _FakeResponse(
            200,
            {"features": [{"id": "X", "assets": {"Burn_Date": {"href": "u"}}}]},
        )

    monkeypatch.setattr(download.httpx, "post", fake_post)
    items = download.search_modis_items(
        (1.0, 2.0, 3.0, 4.0), "2021-01-01", "2021-12-31"
    )
    assert [item["id"] for item in items] == ["X"]
    assert calls == ["https://bad.example/search", "https://good.example/search"]


def test_sign_modis_falls_back_to_next_endpoint(monkeypatch):
    """Сбой первой точки подписи переключает подпись на следующую."""
    monkeypatch.setenv(
        "MODIS_SIGN_URLS", "https://bad-sign.example,https://good-sign.example"
    )
    # Изолируем custom-провайдера, чтобы не ходить в публичный PC.
    monkeypatch.setenv("MODIS_PROVIDER_ORDER", "custom")
    calls: list[str] = []

    def fake_get(url, params, timeout, follow_redirects):
        calls.append(url)
        if "bad-sign" in url:
            return _FakeResponse(500)
        return _FakeResponse(
            200,
            {
                "href": (
                    "https://signed.example/x.tif?"
                    "msft:expiry=2099-01-01T00%3A00%3A00Z"
                )
            },
        )

    monkeypatch.setattr(download.httpx, "get", fake_get)
    signed = download.sign_modis("https://blob.example/x.tif")
    assert "signed.example" in signed
    assert calls == ["https://bad-sign.example", "https://good-sign.example"]


def test_search_modis_items_follows_next_link(monkeypatch):
    """Пагинация STAC: вторая страница не теряется."""
    monkeypatch.setenv("MODIS_PROVIDER_ORDER", "planetary_computer")
    calls: list[tuple[str, str]] = []

    def page(item_id: str, next_href: str | None = None) -> dict:
        payload = {
            "features": [
                {"id": item_id, "assets": {"Burn_Date": {"href": "u"}}}
            ]
        }
        if next_href:
            payload["links"] = [{"rel": "next", "href": next_href, "method": "GET"}]
        return payload

    def fake_post(url, json, timeout, follow_redirects):
        calls.append(("POST", url))
        return _FakeResponse(200, page("A", "https://next.example/page2?token=x"))

    def fake_get(url, timeout, follow_redirects):
        calls.append(("GET", url))
        return _FakeResponse(200, page("B"))

    monkeypatch.setattr(download.httpx, "post", fake_post)
    monkeypatch.setattr(download.httpx, "get", fake_get)

    items = download.search_modis_items(
        (1.0, 2.0, 3.0, 4.0), "2021-01-01", "2021-12-31"
    )
    assert [item["id"] for item in items] == ["A", "B"]
    assert calls[0][0] == "POST"
    assert calls[1] == ("GET", "https://next.example/page2?token=x")


def test_search_modis_items_resolves_relative_next_link(monkeypatch):
    """Относительный ``rel=next`` разрешается относительно текущего URL."""
    monkeypatch.setenv("MODIS_PROVIDER_ORDER", "planetary_computer")
    calls: list[tuple[str, str]] = []

    def page(item_id: str, next_href: str | None = None) -> dict:
        payload = {
            "features": [
                {"id": item_id, "assets": {"Burn_Date": {"href": "u"}}}
            ]
        }
        if next_href:
            payload["links"] = [
                {"rel": "next", "href": next_href, "method": "GET"}
            ]
        return payload

    def fake_post(url, json, timeout, follow_redirects):
        calls.append(("POST", url))
        return _FakeResponse(200, page("A", "page2?token=x"))

    def fake_get(url, timeout, follow_redirects):
        calls.append(("GET", url))
        return _FakeResponse(200, page("B"))

    monkeypatch.setattr(download.httpx, "post", fake_post)
    monkeypatch.setattr(download.httpx, "get", fake_get)

    items = download.search_modis_items(
        (1.0, 2.0, 3.0, 4.0), "2021-01-01", "2021-12-31"
    )
    assert [item["id"] for item in items] == ["A", "B"]
    assert calls[1] == (
        "GET",
        urljoin(download.PC_STAC_SEARCH_URL, "page2?token=x"),
    )

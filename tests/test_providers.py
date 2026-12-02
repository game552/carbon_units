"""Тесты провайдеров источников (E2) без реальной сети.

Проверяется порядок провайдеров из env, fallback на следующего при сбое,
доменная ошибка при отказе всех и запрет сети при ``DOWNLOAD_ENABLED=0``.
"""

from __future__ import annotations

import pytest

from app.core import download, providers


@pytest.fixture(autouse=True)
def _network_opt_in(monkeypatch):
    """Сетевые операции в тестах включаются явно: боевой дефолт — офлайн."""
    monkeypatch.setenv("DOWNLOAD_ENABLED", "1")
    monkeypatch.setenv("CCI_LICENSE_ACCEPTED", "1")


class _StubProvider:
    """Минимальный провайдер для проверки перебора без сети."""

    source_id = download.MODIS_SOURCE_ID

    def __init__(self, name, *, fail=False, items=None):
        self.name = name
        self._fail = fail
        self._items = items or []

    def href_candidates(self, role, tile_key, *, years=None, dates=None):
        return []

    def search_items(self, bbox, date_start, date_end, *, limit=100):
        if self._fail:
            raise download.DownloadError(f"{self.name} недоступен")
        return list(self._items)

    def sign(self, href):
        if self._fail:
            raise download.DownloadError(f"{self.name} недоступен")
        return href + f"?signed={self.name}"


def test_order_from_env_puts_custom_first(monkeypatch):
    """``CCI_PROVIDER_ORDER`` меняет порядок: custom-зеркало раньше CEDA."""
    monkeypatch.setenv(
        "CCI_URL_MIRRORS", "https://mirror.example/{year}/{tile}_{role}.tif"
    )
    monkeypatch.setenv("CCI_PROVIDER_ORDER", "custom,ceda")

    candidates = providers.href_candidates(
        download.CCI_SOURCE_ID, "AGB", "N60E030", years=[2019]
    )
    assert candidates[0][0] == "https://mirror.example/2019/N60E030_AGB.tif"
    assert "dap.ceda.ac.uk" in candidates[0][1]


def test_default_order_primary_then_custom(monkeypatch):
    """По умолчанию основной провайдер идёт первым, зеркала — после него."""
    monkeypatch.delenv("CCI_PROVIDER_ORDER", raising=False)
    monkeypatch.setenv(
        "GFC_URL_MIRRORS", "https://mirror.example/{role}_{tile}.tif"
    )

    candidates = providers.href_candidates(
        download.GFC_SOURCE_ID, "lossyear", "60N_030E"
    )
    assert "storage.googleapis.com" in candidates[0][0]
    assert candidates[0][1] == "https://mirror.example/lossyear_60N_030E.tif"


def test_search_falls_back_to_next_provider(monkeypatch):
    """Сбой первого провайдера: айтемы берутся у следующего."""
    first = _StubProvider("first", fail=True)
    second = _StubProvider(
        "second", items=[{"id": "X", "assets": {"Burn_Date": {"href": "u"}}}]
    )
    monkeypatch.setattr(
        providers, "providers_for", lambda source_id: [first, second]
    )

    items = providers.search_items(
        (1.0, 2.0, 3.0, 4.0), "2021-01-01", "2021-12-31"
    )
    assert [item["id"] for item in items] == ["X"]


def test_sign_falls_back_to_next_provider(monkeypatch):
    """Сбой первого провайдера подписи: используется следующий."""
    first = _StubProvider("first", fail=True)
    second = _StubProvider("second")
    monkeypatch.setattr(
        providers, "providers_for", lambda source_id: [first, second]
    )

    signed = providers.sign("https://blob.example/x.tif")
    assert signed.endswith("?signed=second")


def test_all_providers_fail_raises_download_error(monkeypatch):
    """Если упали все провайдеры — доменная ``DownloadError`` с причиной."""
    monkeypatch.setattr(
        providers,
        "providers_for",
        lambda source_id: [_StubProvider("a", fail=True), _StubProvider("b", fail=True)],
    )

    with pytest.raises(download.DownloadError, match="все провайдеры"):
        providers.search_items((1.0, 2.0, 3.0, 4.0), "2021-01-01", "2021-12-31")
    with pytest.raises(download.DownloadError, match="все провайдеры"):
        providers.sign("https://blob.example/x.tif")


def test_network_disabled_skips_all_providers(monkeypatch):
    """``DOWNLOAD_ENABLED=0``: сеть не вызывается, ошибка до перебора."""
    monkeypatch.setenv("DOWNLOAD_ENABLED", "0")

    def boom(*args, **kwargs):
        raise AssertionError("сетевой вызов при отключённой сети")

    monkeypatch.setattr(download.httpx, "get", boom)
    monkeypatch.setattr(download.httpx, "post", boom)

    with pytest.raises(download.DownloadError, match="сеть отключена"):
        providers.search_items((1.0, 2.0, 3.0, 4.0), "2021-01-01", "2021-12-31")
    with pytest.raises(download.DownloadError, match="сеть отключена"):
        providers.sign("https://blob.example/x.tif")


def test_modis_constructed_url_is_fallback(monkeypatch):
    """Резервный провайдер MODIS строит URL ассета из id айтема."""
    monkeypatch.setenv("MODIS_PROVIDER_ORDER", "constructed")
    item_id = "MCD64A1.A2021213.h20v03.061.2021309115600"

    candidates = providers.href_candidates(
        download.MODIS_SOURCE_ID, "Burn_Date", "h20v03", dates=[item_id]
    )
    expected = download.modis_asset_hrefs(item_id, "Burn_Date", tile_key="h20v03")
    assert candidates == [expected]


def test_custom_cci_provider_selected_via_mirrors(monkeypatch):
    """``CCI_PROVIDER_ORDER=custom`` + зеркала: выбран только custom-провайдер."""
    monkeypatch.setenv(
        "CCI_URL_MIRRORS", "https://mirror.example/{year}/{tile}_{role}.tif"
    )
    monkeypatch.setenv("CCI_PROVIDER_ORDER", "custom")

    selected = providers.providers_for(download.CCI_SOURCE_ID)
    assert [provider.name for provider in selected] == ["custom"]

    candidates = providers.href_candidates(
        download.CCI_SOURCE_ID, "AGB", "N60E030", years=[2019]
    )
    assert candidates == [["https://mirror.example/2019/N60E030_AGB.tif"]]


def test_unknown_provider_name_logs_warning(monkeypatch, caplog):
    """Неизвестное имя в ``*_PROVIDER_ORDER`` пишется в warning, fallback цел."""
    monkeypatch.setenv(
        "CCI_URL_MIRRORS", "https://mirror.example/{year}/{tile}_{role}.tif"
    )
    monkeypatch.setenv("CCI_PROVIDER_ORDER", "custom,does_not_exist")

    with caplog.at_level("WARNING", logger="app.core.providers"):
        selected = providers.providers_for(download.CCI_SOURCE_ID)

    assert [provider.name for provider in selected] == ["custom"]
    assert "does_not_exist" in caplog.text


def test_check_providers_exit_ignores_portal_failures(monkeypatch):
    """Провал порталов-кандидатов не влияет на exit code (они информационные)."""
    from scripts import check_providers

    # Провайдеры CCI/GFC/PC — успех, порталы — провал.
    monkeypatch.setattr(
        check_providers,
        "_range_check",
        lambda name, url, timeout: "[провайдер]" in name,
    )
    monkeypatch.setattr(check_providers, "_stac_check", lambda timeout: True)

    assert check_providers.main() == 0


def test_check_providers_exit_fails_on_integrated_provider(monkeypatch):
    """Провал интегрированного провайдера даёт exit code 1."""
    from scripts import check_providers

    monkeypatch.setattr(
        check_providers, "_range_check", lambda name, url, timeout: False
    )
    monkeypatch.setattr(check_providers, "_stac_check", lambda timeout: True)

    assert check_providers.main() == 1

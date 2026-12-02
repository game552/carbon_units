"""Живая проверка провайдеров, важных для доступа из РФ.

Запускать с целевого хоста (VDS/рабочая машина в РФ):
    RUN_NETWORK_TESTS=1 .venv/Scripts/python.exe -m pytest -q tests/test_providers_rf.py

Тест не входит в обычный CI (маркер ``requires_network``). Он проверяет
реальные URL CEDA/GCS/Planetary Computer и порталы NASA LAADS/GFW/ESA MAAP,
чтобы было видно, какие из них доступны именно из вашей сети.
"""

from __future__ import annotations

import os
import time

import httpx
import pytest

from app.core import download, settings

pytestmark = [
    pytest.mark.requires_network,
    pytest.mark.skipif(
        os.environ.get("RUN_NETWORK_TESTS") != "1",
        reason="живая проверка провайдеров: задайте RUN_NETWORK_TESTS=1",
    ),
]

CCI_URL = download.build_hrefs(
    download.CCI_SOURCE_ID, "AGB", "N60E030", years=[2019]
)[0]
GFC_URL = download.build_hrefs(
    download.GFC_SOURCE_ID, "lossyear", "60N_030E"
)[0]
PC_STAC_URL = settings.modis_stac_urls((download.PC_STAC_SEARCH_URL,))[0]


def _get_ok(url: str, *, headers: dict[str, str] | None = None) -> None:
    """GET с двумя попытками: у CEDA бывают редкие 5xx."""
    last: Exception | None = None
    for _ in range(2):
        try:
            response = httpx.get(
                url,
                headers=headers,
                timeout=settings.download_timeout(),
                follow_redirects=True,
            )
            assert response.status_code < 400, (
                f"{url}: HTTP {response.status_code}"
            )
            return
        except (httpx.HTTPError, AssertionError) as exc:
            last = exc
            time.sleep(1)
    raise AssertionError(f"{url}: {last}")


def test_cci_ceda_reachable() -> None:
    """CEDA отдаёт диапазон CCI (206) — основной CCI-провайдер."""
    _get_ok(CCI_URL, headers={"Range": "bytes=0-1023"})


def test_gfc_gcs_reachable() -> None:
    """GCS отдаёт диапазон GFC (206) — основной GFC-провайдер."""
    _get_ok(GFC_URL, headers={"Range": "bytes=0-1023"})


def test_modis_planetary_computer_stac_reachable() -> None:
    """Planetary Computer STAC отвечает на поиск MODIS."""
    payload = download._modis_search_payload(
        [32.9, 56.6, 33.0, 56.7], "2021-01-01", "2021-12-31", 1
    )
    response = httpx.post(
        PC_STAC_URL,
        json=payload,
        timeout=settings.download_timeout(),
        follow_redirects=True,
    )
    assert response.status_code == 200, f"{PC_STAC_URL}: HTTP {response.status_code}"
    assert isinstance(response.json().get("features"), list)


@pytest.mark.parametrize(
    ("name", "url"),
    [
        ("NASA LAADS", "https://ladsweb.modaps.eosdis.nasa.gov"),
        ("Global Forest Watch", "https://data.globalforestwatch.org"),
        ("ESA MAAP", "https://portal.maap.eo.esa.int"),
    ],
)
def test_candidate_portals_reachable(name: str, url: str) -> None:
    """Порталы-кандидаты для адаптеров; проверка доступности из вашей сети."""
    _get_ok(url)

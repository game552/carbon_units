"""Проверка доступности агрегаторов CCI/GFC/MODIS.

Запускать с целевого хоста (например, из РФ):
    .venv/Scripts/python.exe scripts/check_providers.py

Проверяются реальные URL, а не только корни сайтов: диапазонный GET CCI/GFC,
STAC-поиск MODIS и архив NASA LAADS. Сеть нужна; по умолчанию сервис офлайн.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.core import download, settings  # noqa: E402


def _range_check(name: str, url: str, timeout: float) -> bool:
    try:
        started = time.monotonic()
        response = httpx.get(
            url, headers={"Range": "bytes=0-1023"}, timeout=timeout, follow_redirects=True
        )
        elapsed = time.monotonic() - started
        ok = response.status_code in (200, 206)
        print(f"{name}: {'OK' if ok else 'FAIL'} HTTP {response.status_code} {elapsed:.2f}s")
        return ok
    except httpx.HTTPError as exc:
        print(f"{name}: FAIL {exc}")
        return False


def _stac_check(timeout: float) -> bool:
    url = settings.modis_stac_urls((download.PC_STAC_SEARCH_URL,))[0]
    payload = download._modis_search_payload(
        [32.9, 56.6, 33.0, 56.7], "2021-01-01", "2021-12-31", 1
    )
    try:
        started = time.monotonic()
        response = httpx.post(url, json=payload, timeout=timeout, follow_redirects=True)
        elapsed = time.monotonic() - started
        ok = response.status_code == 200
        print(
            f"[провайдер] MODIS STAC ({url}): "
            f"{'OK' if ok else 'FAIL'} HTTP {response.status_code} {elapsed:.2f}s"
        )
        return ok
    except httpx.HTTPError as exc:
        print(f"[провайдер] MODIS STAC ({url}): FAIL {exc}")
        return False


def main() -> int:
    timeout = settings.download_timeout()
    cci_url = download.build_hrefs(
        download.CCI_SOURCE_ID, "AGB", "N60E030", years=[2019]
    )[0]
    gfc_url = download.build_hrefs(
        download.GFC_SOURCE_ID, "lossyear", "60N_030E"
    )[0]
    results = [
        _range_check(f"[провайдер] CCI CEDA ({cci_url})", cci_url, timeout),
        _range_check(f"[провайдер] GFC GCS ({gfc_url})", gfc_url, timeout),
        _stac_check(timeout),
    ]
    # Порталы-кандидаты информационные: их недоступность не влияет на exit code.
    _range_check(
        "[портал, адаптер не подключён] NASA LAADS",
        "https://ladsweb.modaps.eosdis.nasa.gov/archive/allData/61/MCD64A1/",
        timeout,
    )
    _range_check(
        "[портал, адаптер не подключён] Global Forest Watch",
        "https://data.globalforestwatch.org",
        timeout,
    )
    _range_check(
        "[портал, адаптер не подключён] ESA MAAP",
        "https://portal.maap.eo.esa.int",
        timeout,
    )
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())

"""Сетевой фундамент загрузки тайлов (E2a): URL, подпись PC, HTTP/COG.

Модуль не читает БД и не материализует файлы — это задачи
:mod:`app.core.clip`. Здесь собраны:

* построение не подписанных URL по известным шаблонам
  (:func:`build_hrefs`) для CCI, GFC и MODIS;
* подпись MODIS через публичный Planetary Computer
  (:func:`sign_modis`) с кэшем в памяти и обновлением по ``msft:expiry``;
* лёгкие HTTP-проверки (:func:`head_check`) и открытие удалённого COG
  через ``/vsicurl/`` (:func:`open_remote`).

Сетевые вызовы запрещены при ``DOWNLOAD_ENABLED=0``: тогда поднимается
:class:`DownloadError` с сообщением «сеть отключена». Подписанные URL не
персистятся: кэш живёт только в процессе.
"""

from __future__ import annotations

import re
import time
from datetime import datetime
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import parse_qs, urlparse

import httpx
import rasterio

from app.core import settings

# ------------------------------- источники -------------------------------

CCI_SOURCE_ID = "CCI_V7"
GFC_SOURCE_ID = "GFC_2025_V113"
MODIS_SOURCE_ID = "MODIS_MCD64A1_061"

# Шаблоны не подписанных URL.
CCI_URL_TEMPLATE = (
    "https://dap.ceda.ac.uk/neodc/esacci/biomass/data/agb/maps/v7.0/"
    "geotiff/{year}/{tile}_ESACCI-BIOMASS-L4-{role}-MERGED-100m-{year}-fv7.0.tif"
)
GFC_URL_TEMPLATE = (
    "https://storage.googleapis.com/earthenginepartners-hansen/GFC-2025-v1.13/"
    "Hansen_GFC-2025-v1.13_{role}_{tile}.tif"
)
MODIS_URL_TEMPLATE = (
    "https://modiseuwest.blob.core.windows.net/modis-061-cogs/"
    "MCD64A1/{hh}/{vv}/{date}/{item_id}_{asset}.tif"
)

# Публичные конечные точки Planetary Computer.
PC_SIGN_URL = "https://planetarycomputer.microsoft.com/api/sas/v1/sign"
PC_STAC_SEARCH_URL = "https://planetarycomputer.microsoft.com/api/stac/v1/search"
MODIS_COLLECTION = "modis-64A1-061"

# Роли CCI и GFC, которые умеет строить build_hrefs.
CCI_ROLES = ("AGB", "AGB_SD")
GFC_ROLES = ("treecover2000", "lossyear", "datamask")
MODIS_ASSETS = ("Burn_Date", "Burn_Date_Uncertainty", "QA")

# Идентификатор айтема MODIS: MCD64A1.A2021213.h20v03.061.2021309115600.
_MODIS_ITEM_RE = re.compile(
    r"^MCD64A1\.A(?P<date>\d{7})\.(?P<tile>h\d{2}v\d{2})\.\d+\.(?P<prodtime>\d+)$"
)

# Запас времени до истечения подписи, при котором её обновляем (секунды).
_SIGN_MARGIN = 60.0
# Срок жизни подписи, если поле ``msft:expiry`` не разобралось.
_SIGN_FALLBACK_TTL = 300.0

# Кэш подписей в процессе: href -> (signed_href, expiry_unix_ts).
_SIGN_CACHE: dict[str, tuple[str, float]] = {}


class DownloadError(RuntimeError):
    """Сетевая ошибка загрузки: запрет сети, таймаут, 404/5xx, битый ответ."""


class LicenseNotAccepted(DownloadError):
    """Лицензия источника не принята (или сервер ответил 401/403)."""


# ------------------------------- сеть -------------------------------


def ensure_network_enabled() -> None:
    """Бросает :class:`DownloadError`, если сеть отключена настройкой."""
    if not settings.download_enabled():
        raise DownloadError("сеть отключена (DOWNLOAD_ENABLED=0)")


def _reset_sign_cache() -> None:
    """Очищает кэш подписей (для тестов)."""
    _SIGN_CACHE.clear()


def _http_error(exc: Exception, url: str) -> DownloadError:
    """Приводит сетевую ошибку httpx к доменному исключению."""
    return DownloadError(f"сетевая ошибка при запросе {url}: {exc}")


def _check_status(status: int, url: str) -> None:
    """Маппит HTTP-статус на доменные исключения."""
    if status in (401, 403):
        raise LicenseNotAccepted(
            f"доступ запрещён (HTTP {status}) для {url}: лицензия не принята"
        )
    if status == 404:
        raise DownloadError(f"ресурс не найден (HTTP 404): {url}")
    if status >= 400:
        raise DownloadError(f"HTTP {status} при запросе {url}")


# --------------------------- построение URL ---------------------------


def _cci_href(year: int, role: str, tile_key: str) -> str:
    """URL одного канала CCI за год (без подписи)."""
    if role not in CCI_ROLES:
        raise ValueError(f"недопустимая роль CCI {role!r}; ожидается {CCI_ROLES}")
    return CCI_URL_TEMPLATE.format(year=int(year), role=role, tile=tile_key)


def _gfc_href(role: str, tile_key: str) -> str:
    """URL одного слоя GFC (без подписи)."""
    if role not in GFC_ROLES:
        raise ValueError(f"недопустимая роль GFC {role!r}; ожидается {GFC_ROLES}")
    return GFC_URL_TEMPLATE.format(role=role, tile=tile_key)


def _parse_modis_item_id(item_id: str) -> tuple[str, str, str]:
    """Разбирает id айтема MODIS -> ``(date_token, tile, prodtime)``."""
    match = _MODIS_ITEM_RE.match(str(item_id))
    if match is None:
        raise ValueError(f"не удалось разобрать идентификатор MODIS: {item_id!r}")
    return match.group("date"), match.group("tile"), match.group("prodtime")


def _tile_hv(tile_key: str) -> tuple[str, str]:
    """Из ``h20v03`` -> ``("20", "03")``."""
    match = re.fullmatch(r"h(\d{2})v(\d{2})", str(tile_key))
    if match is None:
        raise ValueError(f"недопустимый ключ тайла MODIS {tile_key!r}; ожидается hHHvVV")
    return match.group(1), match.group(2)


def _modis_href(
    item_id: str, tile_key: str, date_token: str, prodtime: str, asset: str
) -> str:
    """URL одного ассета MODIS в контейнере ``modis-061-cogs`` (без подписи)."""
    hh, vv = _tile_hv(tile_key)
    return MODIS_URL_TEMPLATE.format(
        hh=hh,
        vv=vv,
        date=date_token,
        item_id=item_id,
        asset=asset,
    )


def build_hrefs(
    source_id: str,
    role: str,
    tile_key: str,
    *,
    years: Iterable[int] | None = None,
    dates: Sequence[str | Mapping[str, Any]] | None = None,
) -> list[str]:
    """Не подписанные URL тайлов/слоёв по известным шаблонам.

    * CCI: ``years`` — годы; ``role`` — ``AGB``/``AGB_SD``; по URL на год.
    * GFC: ``role`` — ``treecover2000``/``lossyear``/``datamask``; один URL.
    * MODIS: ``dates`` — идентификаторы айтемов (``MCD64A1.A...``) или
      словари с ``item_id`` либо ``date``/``prodtime``; по URL на айтем.

    Порядок результата детерминирован (порядок ``years``/``dates``).
    """
    if source_id == CCI_SOURCE_ID:
        if years is None:
            raise ValueError("для CCI необходимо передать years")
        return [_cci_href(year, role, tile_key) for year in years]

    if source_id == GFC_SOURCE_ID:
        return [_gfc_href(role, tile_key)]

    if source_id == MODIS_SOURCE_ID:
        if dates is None:
            raise ValueError("для MODIS необходимо передать dates")
        hrefs: list[str] = []
        for entry in dates:
            if isinstance(entry, str):
                item_id = entry
                date_token, tile, prodtime = _parse_modis_item_id(item_id)
            elif isinstance(entry, Mapping):
                if entry.get("item_id"):
                    item_id = str(entry["item_id"])
                    date_token, tile, prodtime = _parse_modis_item_id(item_id)
                else:
                    date_token = str(entry["date"])
                    prodtime = str(entry["prodtime"])
                    tile = str(entry.get("tile_key") or tile_key)
                    item_id = f"MCD64A1.A{date_token}.{tile}.061.{prodtime}"
            else:
                raise TypeError(f"недопустимый элемент dates: {entry!r}")
            hrefs.append(_modis_href(item_id, tile, date_token, prodtime, role))
        return hrefs

    raise ValueError(f"неизвестный источник {source_id!r}")


# --------------------------- подпись MODIS ---------------------------


def _signed_expiry(signed_href: str) -> float | None:
    """Момент истечения подписи из параметра ``msft:expiry`` (unix ts)."""
    query = parse_qs(urlparse(signed_href).query)
    raw = query.get("msft:expiry")
    if not raw:
        return None
    try:
        moment = datetime.fromisoformat(raw[0].replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment.timestamp()


def sign_modis(href: str) -> str:
    """Подписывает href через Planetary Computer ``/sign`` с кэшем в памяти.

    Подпись переиспользуется, пока до истечения не осталось меньше
    ``_SIGN_MARGIN`` секунд. При ``DOWNLOAD_ENABLED=0`` — :class:`DownloadError`.
    """
    ensure_network_enabled()
    now = time.time()
    cached = _SIGN_CACHE.get(href)
    if cached is not None and cached[1] - _SIGN_MARGIN > now:
        return cached[0]

    timeout = settings.download_timeout()
    try:
        response = httpx.get(
            PC_SIGN_URL,
            params={"href": href},
            timeout=timeout,
            follow_redirects=True,
        )
    except httpx.HTTPError as exc:
        raise _http_error(exc, PC_SIGN_URL) from exc
    _check_status(response.status_code, PC_SIGN_URL)
    try:
        payload = response.json()
        signed = str(payload["href"])
    except (ValueError, KeyError, TypeError) as exc:
        raise DownloadError(f"некорректный ответ подписи PC: {exc}") from exc

    expiry = _signed_expiry(signed)
    if expiry is None:
        expiry = now + _SIGN_FALLBACK_TTL
    _SIGN_CACHE[href] = (signed, expiry)
    return signed


# --------------------------- HTTP / COG ---------------------------


def head_check(url: str) -> tuple[int, int | None]:
    """Проверяет доступность URL через HEAD; возвращает ``(статус, размер)``.

    401/403 -> :class:`LicenseNotAccepted`, прочие ошибки -> :class:`DownloadError`.
    """
    ensure_network_enabled()
    timeout = settings.download_timeout()
    try:
        response = httpx.head(url, timeout=timeout, follow_redirects=True)
    except httpx.HTTPError as exc:
        raise _http_error(exc, url) from exc
    _check_status(response.status_code, url)
    raw_size = response.headers.get("content-length")
    size = int(raw_size) if raw_size and raw_size.isdigit() else None
    return response.status_code, size


def gdal_timeout_env() -> dict[str, str]:
    """Опции GDAL для сетевых чтений ``/vsicurl/`` из ``DOWNLOAD_TIMEOUT``.

    Синхронный ``POST /calculate`` не должен зависать на медленном источнике:
    ограничиваем общий и соединительный таймауты, отключаем лишний HEAD
    и задаём небольшое число повторов.

    Публичный helper: :func:`open_remote` применяет его при открытии, а
    :mod:`app.core.clip` оборачивает им сами чтения окна (``read(window=...)``),
    чтобы таймауты действовали не только на ``open``.
    """
    seconds = f"{settings.download_timeout():g}"
    return {
        "GDAL_HTTP_TIMEOUT": seconds,
        "GDAL_HTTP_CONNECTTIMEOUT": seconds,
        "CPL_VSIL_CURL_USE_HEAD": "NO",
        "GDAL_HTTP_MAX_RETRY": "2",
        "GDAL_HTTP_RETRY_DELAY": "1",
    }


def open_remote(url: str) -> rasterio.DatasetReader:
    """Открывает удалённый COG через GDAL ``/vsicurl/`` (без скачивания целиком)."""
    ensure_network_enabled()
    vsi = url if url.startswith("/vsicurl/") else "/vsicurl/" + url
    try:
        with rasterio.Env(**gdal_timeout_env()):
            return rasterio.open(vsi)
    except rasterio.errors.RasterioIOError as exc:
        raise DownloadError(f"не удалось открыть удалённый растр {url}: {exc}") from exc


def search_modis_items(
    bbox: Sequence[float],
    date_start: str,
    date_end: str,
    *,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Ищет айтемы ``modis-64A1-061`` в PC STAC по bbox и диапазону дат.

    Возвращает список словарей вида ``{"id": ..., "assets": {имя: {"href": ...}}}``.
    """
    ensure_network_enabled()
    payload = {
        "collections": [MODIS_COLLECTION],
        "bbox": [float(value) for value in bbox],
        "datetime": f"{date_start}/{date_end}",
        "limit": int(limit),
    }
    timeout = settings.download_timeout()
    try:
        response = httpx.post(
            PC_STAC_SEARCH_URL, json=payload, timeout=timeout, follow_redirects=True
        )
    except httpx.HTTPError as exc:
        raise _http_error(exc, PC_STAC_SEARCH_URL) from exc
    _check_status(response.status_code, PC_STAC_SEARCH_URL)
    try:
        features = response.json().get("features", [])
    except (ValueError, AttributeError) as exc:
        raise DownloadError(f"некорректный ответ STAC поиска: {exc}") from exc
    items: list[dict[str, Any]] = []
    for feature in features:
        if not isinstance(feature, Mapping):
            continue
        item_id = feature.get("id")
        assets = feature.get("assets")
        if not item_id or not isinstance(assets, Mapping):
            continue
        items.append({"id": str(item_id), "assets": dict(assets)})
    return items


__all__ = [
    "CCI_ROLES",
    "CCI_SOURCE_ID",
    "DownloadError",
    "GFC_ROLES",
    "GFC_SOURCE_ID",
    "LicenseNotAccepted",
    "MODIS_ASSETS",
    "MODIS_SOURCE_ID",
    "build_hrefs",
    "ensure_network_enabled",
    "gdal_timeout_env",
    "head_check",
    "open_remote",
    "search_modis_items",
    "sign_modis",
]
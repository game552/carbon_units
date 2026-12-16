"""Сетевой фундамент загрузки тайлов (E2a): URL, подпись, HTTP/COG.

Модуль не читает БД и не материализует файлы — это задачи
:mod:`app.core.clip`. Здесь собраны:

* построение не подписанных URL по известным шаблонам
  (:func:`build_hrefs`) и всех зеркал (:func:`href_candidates`) для CCI,
  GFC и MODIS;
* подпись MODIS через первый доступный сервис из ``MODIS_SIGN_URLS``
  (:func:`sign_modis`) с кэшем в памяти и обновлением по ``msft:expiry``;
* поиск айтемов MODIS через ``MODIS_STAC_URLS`` с переходом на следующую
  точку при сбое (:func:`search_modis_items`);
* открытие удалённого COG через ``/vsicurl/`` (:func:`open_remote`).

Сетевые вызовы запрещены при ``DOWNLOAD_ENABLED=0`` (боевой дефолт): тогда
поднимается :class:`DownloadError` с сообщением «сеть отключена».
Подписанные URL не персистятся: кэш живёт только в процессе.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import parse_qs, urljoin, urlparse

import httpx
import rasterio

from app.core import settings

logger = logging.getLogger(__name__)

# ------------------------------- источники -------------------------------

CCI_SOURCE_ID = "CCI_V7"
GFC_SOURCE_ID = "GFC_2025_V113"
MODIS_SOURCE_ID = "MODIS_MCD64A1_061"

# Шаблоны не подписанных URL.
CCI_URL_TEMPLATE = (
    "https://dap.ceda.ac.uk/neodc/esacci/biomass/data/agb/maps/v7.0/"
    "geotiff/{year}/{tile}_ESACCI-BIOMASS-L4-{role}-MERGED-100m-{year}-fv7.0.tif"
)
# Тот же файл на альтернативном хосте CEDA: dap.ceda.ac.uk иногда отвечает
# 500 на Range-запросы, из-за чего GDAL не может открыть COG.
CCI_ALTERNATE_URL_TEMPLATE = (
    "https://data.ceda.ac.uk/neodc/esacci/biomass/data/agb/maps/v7.0/"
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
# Предел числа подписей в памяти (старые/просроченные вытесняются).
_SIGN_CACHE_LIMIT = 512


class DownloadError(RuntimeError):
    """Сетевая ошибка загрузки: запрет сети, таймаут, 404/5xx, битый ответ."""


class LicenseNotAccepted(DownloadError):
    """Лицензия источника не принята (или сервер ответил 401/403)."""


class TileNotFound(DownloadError):
    """Тайл/ресурс не найден (HTTP 404)."""


class PermanentDownloadError(DownloadError):
    """Постоянная HTTP-ошибка (4xx кроме 404/408/429): повторять бессмысленно."""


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
        raise TileNotFound(f"ресурс не найден (HTTP 404): {url}")
    if status >= 400:
        raise DownloadError(f"HTTP {status} при запросе {url}")


# --------------------------- построение URL ---------------------------


def _cci_href(
    year: int, role: str, tile_key: str, template: str = CCI_URL_TEMPLATE
) -> str:
    """URL одного канала CCI за год (без подписи)."""
    if role not in CCI_ROLES:
        raise ValueError(f"недопустимая роль CCI {role!r}; ожидается {CCI_ROLES}")
    return template.format(year=int(year), role=role, tile=tile_key)


def _gfc_href(
    role: str, tile_key: str, template: str = GFC_URL_TEMPLATE
) -> str:
    """URL одного слоя GFC (без подписи)."""
    if role not in GFC_ROLES:
        raise ValueError(f"недопустимая роль GFC {role!r}; ожидается {GFC_ROLES}")
    return template.format(role=role, tile=tile_key)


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


def _templates(source_id: str) -> tuple[str, ...]:
    """URL-шаблоны источника в порядке приоритета (зеркала из env)."""
    if source_id == CCI_SOURCE_ID:
        return settings.cci_url_mirrors((CCI_URL_TEMPLATE,))
    if source_id == GFC_SOURCE_ID:
        return settings.gfc_url_mirrors((GFC_URL_TEMPLATE,))
    raise ValueError(f"у источника {source_id!r} нет URL-шаблонов")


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
        template = _templates(source_id)[0]
        return [_cci_href(year, role, tile_key, template) for year in years]

    if source_id == GFC_SOURCE_ID:
        template = _templates(source_id)[0]
        return [_gfc_href(role, tile_key, template)]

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


def href_candidates(
    source_id: str,
    role: str,
    tile_key: str,
    *,
    years: Iterable[int] | None = None,
    dates: Sequence[str | Mapping[str, Any]] | None = None,
) -> list[list[str]]:
    """Варианты URL по каждому году/айтему: первый — основной, далее зеркала.

    Порядок провайдеров задаётся env (``CCI_PROVIDER_ORDER`` и т.п.) и
    реализован в :mod:`app.core.providers`; здесь оставлена совместимая
    обёртка для ``clip`` и внешнего кода.
    """
    # Ленивый импорт: providers зависит от download (константы/примитивы).
    from app.core import providers

    return providers.href_candidates(
        source_id, role, tile_key, years=years, dates=dates
    )


def modis_asset_hrefs(
    item: str | Mapping[str, Any], asset: str, *, tile_key: str | None = None
) -> list[str]:
    """Сконструированные URL ассета MODIS (резерв, если STAC href не открылся)."""
    if isinstance(item, Mapping):
        item_id = str(item.get("item_id") or "").strip()
        if not item_id:
            date_token = str(item["date"])
            prodtime = str(item["prodtime"])
            tile = str(item.get("tile_key") or tile_key or "")
            item_id = f"MCD64A1.A{date_token}.{tile}.061.{prodtime}"
    else:
        item_id = str(item)
    date_token, tile, prodtime = _parse_modis_item_id(item_id)
    return [_modis_href(item_id, tile, date_token, prodtime, asset)]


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


def _sign_once(url: str, href: str) -> str:
    """Один запрос подписи к конкретной конечной точке."""
    timeout = settings.download_timeout()
    try:
        response = httpx.get(
            url,
            params={"href": href},
            timeout=timeout,
            follow_redirects=True,
        )
    except httpx.HTTPError as exc:
        raise _http_error(exc, url) from exc
    _check_status(response.status_code, url)
    try:
        payload = response.json()
        return str(payload["href"])
    except (ValueError, KeyError, TypeError) as exc:
        raise DownloadError(f"некорректный ответ подписи {url}: {exc}") from exc


def _trim_sign_cache(now: float) -> None:
    """Удаляет просроченные подписи и держит размер кэша ограниченным."""
    if len(_SIGN_CACHE) <= _SIGN_CACHE_LIMIT:
        return
    for key, (_, expiry) in list(_SIGN_CACHE.items()):
        if expiry <= now:
            _SIGN_CACHE.pop(key, None)
    while len(_SIGN_CACHE) > _SIGN_CACHE_LIMIT:
        _SIGN_CACHE.pop(next(iter(_SIGN_CACHE)))


def sign_modis(href: str) -> str:
    """Подписывает href через провайдеров MODIS в порядке env.

    Конечные точки подписи выбираются :mod:`app.core.providers`
    (``MODIS_PROVIDER_ORDER``; по умолчанию Planetary Computer, затем
    custom-зеркала). Подпись кэшируется в памяти до ``msft:expiry``.
    При ``DOWNLOAD_ENABLED=0`` — :class:`DownloadError`.
    """
    ensure_network_enabled()
    now = time.time()
    cached = _SIGN_CACHE.get(href)
    if cached is not None and cached[1] - _SIGN_MARGIN > now:
        return cached[0]

    # Ленивый импорт: providers зависит от download (константы/примитивы).
    from app.core import providers

    signed = providers.sign(href)
    expiry = _signed_expiry(signed)
    if expiry is None:
        expiry = now + _SIGN_FALLBACK_TTL
    _SIGN_CACHE[href] = (signed, expiry)
    _trim_sign_cache(now)
    return signed


# --------------------------- HTTP / COG ---------------------------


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
        "GDAL_HTTP_MAX_RETRY": str(
            max(0, settings.download_max_attempts() - 1)
        ),
        "GDAL_HTTP_RETRY_DELAY": f"{settings.download_retry_delay():g}",
    }


def _http_status_from_error(text: str) -> int | None:
    """Извлекает HTTP-статус из текста ошибки GDAL/libcurl (или ``None``)."""
    match = re.search(
        r"HTTP(?:/\d(?:\.\d)?)?(?:\s+(?:response|error))?"
        r"\s*(?:code)?\s*[: ]\s*(\d{3})\b",
        text,
        re.IGNORECASE,
    )
    return int(match.group(1)) if match else None


def retry_delay_seconds(attempt: int) -> float:
    """Экспоненциальная пауза перед повтором (``attempt`` с 0), с потолком 30 с."""
    return min(30.0, settings.download_retry_delay() * (2 ** attempt))


def open_remote(url: str) -> rasterio.DatasetReader:
    """Открывает удалённый COG через GDAL ``/vsicurl/`` (без скачивания целиком).

    При 5xx/сетевых сбоях делает настраиваемые повторы с экспоненциальной
    паузой; 404 и ошибки лицензии не повторяются.
    """
    ensure_network_enabled()
    vsi = url if url.startswith("/vsicurl/") else "/vsicurl/" + url
    attempts = settings.download_max_attempts()
    last_error: rasterio.errors.RasterioIOError | None = None
    for attempt in range(attempts):
        try:
            with rasterio.Env(**gdal_timeout_env()):
                return rasterio.open(vsi)
        except rasterio.errors.RasterioIOError as exc:
            text = str(exc)
            status = _http_status_from_error(text)
            if status == 404 or (status is None and "404" in text):
                raise TileNotFound(
                    f"ресурс не найден (HTTP 404): {url}: {exc}"
                ) from exc
            if status in (401, 403):
                raise LicenseNotAccepted(
                    f"доступ запрещён (HTTP {status}) для {url}: "
                    f"лицензия не принята"
                ) from exc
            if status is not None and 400 <= status < 500 and status not in (
                408,
                429,
            ):
                raise PermanentDownloadError(
                    f"HTTP {status} при открытии {url}: {exc}"
                ) from exc
            last_error = exc
            if attempt + 1 < attempts:
                delay = retry_delay_seconds(attempt)
                logger.warning(
                    "не удалось открыть %s (попытка %d/%d): %s; повтор через %.1f с",
                    url,
                    attempt + 1,
                    attempts,
                    exc,
                    delay,
                )
                time.sleep(delay)
    raise DownloadError(
        f"не удалось открыть удалённый растр {url}: {last_error}"
    ) from last_error


def _next_modis_link(payload: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Ссылка ``rel=next`` из ответа STAC (если есть)."""
    links = payload.get("links")
    if not isinstance(links, list):
        return None
    for link in links:
        if isinstance(link, Mapping) and link.get("rel") == "next" and link.get("href"):
            return link
    return None


def _extract_modis_items(features: Any) -> list[dict[str, Any]]:
    """Нормализует ``features`` STAC-ответа в список айтемов."""
    if not isinstance(features, list):
        return []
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


def _search_modis_once(url: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Запрос STAC с пагинацией по ``links[rel=next]``."""
    timeout = settings.download_timeout()
    items: list[dict[str, Any]] = []
    next_url: str | None = url
    next_payload: dict[str, Any] = payload
    method = "POST"
    for _page in range(50):
        try:
            if method == "POST":
                response = httpx.post(
                    next_url, json=next_payload, timeout=timeout, follow_redirects=True
                )
            else:
                response = httpx.get(
                    next_url, timeout=timeout, follow_redirects=True
                )
        except httpx.HTTPError as exc:
            raise _http_error(exc, next_url) from exc
        _check_status(response.status_code, next_url)
        try:
            data = response.json()
        except (ValueError, AttributeError) as exc:
            raise DownloadError(
                f"некорректный ответ STAC {next_url}: {exc}"
            ) from exc
        if not isinstance(data, Mapping):
            raise DownloadError(f"некорректный ответ STAC {next_url}: не объект")
        items.extend(_extract_modis_items(data.get("features")))
        link = _next_modis_link(data)
        if link is None:
            return items
        # Относительный rel=next разрешаем относительно текущей страницы.
        next_url = urljoin(next_url, str(link["href"]))
        next_payload = dict(link.get("body") or payload)
        method = str(link.get("method") or "GET").upper()
    raise DownloadError(f"STAC {url}: слишком много страниц пагинации")


def _modis_search_payload(
    bbox: Sequence[float],
    date_start: str,
    date_end: str,
    limit: int,
) -> dict[str, Any]:
    """Тело STAC-запроса айтемов ``modis-64A1-061``."""
    return {
        "collections": [MODIS_COLLECTION],
        "bbox": [float(value) for value in bbox],
        "datetime": f"{date_start}/{date_end}",
        "limit": int(limit),
    }


def search_modis_items(
    bbox: Sequence[float],
    date_start: str,
    date_end: str,
    *,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Ищет айтемы ``modis-64A1-061`` в STAC, перебирая провайдеров.

    Порядок провайдеров (Planetary Computer, custom-зеркала, резерв) задаётся
    ``MODIS_PROVIDER_ORDER`` и реализован в :mod:`app.core.providers`. Если
    все провайдеры недоступны — :class:`DownloadError`.
    """
    ensure_network_enabled()
    # Ленивый импорт: providers зависит от download (константы/примитивы).
    from app.core import providers

    return providers.search_items(bbox, date_start, date_end, limit=limit)


__all__ = [
    "CCI_ROLES",
    "CCI_SOURCE_ID",
    "DownloadError",
    "GFC_ROLES",
    "GFC_SOURCE_ID",
    "LicenseNotAccepted",
    "MODIS_ASSETS",
    "MODIS_SOURCE_ID",
    "TileNotFound",
    "build_hrefs",
    "ensure_network_enabled",
    "gdal_timeout_env",
    "href_candidates",
    "modis_asset_hrefs",
    "open_remote",
    "retry_delay_seconds",
    "search_modis_items",
    "sign_modis",
]
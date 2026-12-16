"""Провайдеры источников (E2): настраиваемый порядок агрегаторов и fallback.

Провайдер — именованный способ получить URL тайлов/ассетов источника.
Порядок задаётся переменными окружения ``CCI_PROVIDER_ORDER``,
``GFC_PROVIDER_ORDER`` и ``MODIS_PROVIDER_ORDER`` (по умолчанию основной
агрегатор, затем ``custom``). Если провайдер недоступен, используется
следующий; если упали все — поднимается :class:`app.core.download.DownloadError`
с короткой причиной.

Низкоуровневые построители URL, HTTP и кэш подписи остаются в
:mod:`app.core.download`; здесь только композиция и порядок. Поэтому
публичные функции ``download`` продолжают работать, а провайдеры можно
подменять без правки кода — достаточно env.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Protocol, Sequence

from app.core import download, settings

logger = logging.getLogger(__name__)


class Provider(Protocol):
    """Контракт провайдера: имя и варианты URL по годам/датам."""

    name: str
    source_id: str

    def href_candidates(
        self,
        role: str,
        tile_key: str,
        *,
        years: Iterable[int] | None = None,
        dates: Sequence[str | Mapping[str, Any]] | None = None,
    ) -> list[list[str]]:
        """URL-варианты по каждому элементу: ``[элемент][провайдер/зеркало]``."""


# --------------------------- CCI / GFC ---------------------------


@dataclass(frozen=True)
class CciProvider:
    """Провайдер CCI: набор URL-шаблонов (CEDA или custom-зеркала)."""

    name: str
    templates: tuple[str, ...]
    source_id: str = download.CCI_SOURCE_ID

    def href_candidates(
        self,
        role: str,
        tile_key: str,
        *,
        years: Iterable[int] | None = None,
        dates: Sequence[str | Mapping[str, Any]] | None = None,
    ) -> list[list[str]]:
        if years is None:
            raise ValueError("для CCI необходимо передать years")
        return [
            [
                download._cci_href(int(year), role, tile_key, template)
                for template in self.templates
            ]
            for year in years
        ]


@dataclass(frozen=True)
class GfcProvider:
    """Провайдер GFC: набор URL-шаблонов (GCS или custom-зеркала)."""

    name: str
    templates: tuple[str, ...]
    source_id: str = download.GFC_SOURCE_ID

    def href_candidates(
        self,
        role: str,
        tile_key: str,
        *,
        years: Iterable[int] | None = None,
        dates: Sequence[str | Mapping[str, Any]] | None = None,
    ) -> list[list[str]]:
        return [
            [
                download._gfc_href(role, tile_key, template)
                for template in self.templates
            ]
        ]


# ------------------------------- MODIS -------------------------------


@dataclass(frozen=True)
class ModisStacProvider:
    """Провайдер MODIS через STAC-поиск и подпись (Planetary Computer/custom)."""

    name: str
    stac_urls: tuple[str, ...] = ()
    sign_urls: tuple[str, ...] = ()
    source_id: str = download.MODIS_SOURCE_ID

    def href_candidates(
        self,
        role: str,
        tile_key: str,
        *,
        years: Iterable[int] | None = None,
        dates: Sequence[str | Mapping[str, Any]] | None = None,
    ) -> list[list[str]]:
        # STAC-провайдер не строит URL: href приходит из ответа STAC.
        return []

    def search_items(
        self,
        bbox: Sequence[float],
        date_start: str,
        date_end: str,
        *,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Ищет айтемы, перебирая все свои STAC-конечные точки."""
        payload = download._modis_search_payload(bbox, date_start, date_end, limit)
        last_error: download.DownloadError | None = None
        license_error: download.LicenseNotAccepted | None = None
        for url in self.stac_urls:
            try:
                items = download._search_modis_once(url, payload)
            except download.LicenseNotAccepted as exc:
                license_error = exc
                continue
            except download.DownloadError as exc:
                last_error = exc
                continue
            if items:
                return items
        if license_error is not None:
            raise license_error
        if last_error is not None:
            raise last_error
        return []

    def sign(self, href: str) -> str:
        """Подписывает href, перебирая все свои конечные точки подписи."""
        last_error: download.DownloadError | None = None
        license_error: download.LicenseNotAccepted | None = None
        for url in self.sign_urls:
            try:
                return download._sign_once(url, href)
            except download.LicenseNotAccepted as exc:
                license_error = exc
                continue
            except download.DownloadError as exc:
                last_error = exc
                continue
        if license_error is not None:
            raise license_error
        if last_error is not None:
            raise last_error
        raise download.DownloadError(
            f"у провайдера MODIS {self.name!r} нет конечных точек подписи"
        )


@dataclass(frozen=True)
class ModisConstructedProvider:
    """Резервный провайдер MODIS: URL ассетов строятся из id айтема."""

    name: str = "constructed"
    source_id: str = download.MODIS_SOURCE_ID

    def href_candidates(
        self,
        role: str,
        tile_key: str,
        *,
        years: Iterable[int] | None = None,
        dates: Sequence[str | Mapping[str, Any]] | None = None,
    ) -> list[list[str]]:
        if dates is None:
            raise ValueError("для MODIS необходимо передать dates")
        return [
            download.modis_asset_hrefs(entry, role, tile_key=tile_key)
            for entry in dates
        ]


# --------------------------- порядок ---------------------------


def _select(
    available: Sequence[Provider], order: Sequence[str]
) -> list[Provider]:
    """Упорядочивает доступные провайдеры по env; неизвестные имена пропускает.

    Если в ``order`` нет ни одного доступного имени, возвращаются все
    доступные в исходном порядке — источник не должен остаться без провайдера.
    """
    by_name = {provider.name: provider for provider in available}
    unknown = [name for name in order if name not in by_name]
    if unknown:
        logger.warning(
            "неизвестные или недоступные провайдеры в порядке: %s (доступны: %s)",
            ", ".join(unknown),
            ", ".join(by_name) or "нет",
        )
    selected = [by_name[name] for name in order if name in by_name]
    return selected or list(available)


def providers_for(source_id: str) -> list[Provider]:
    """Провайдеры источника в порядке из env (E2)."""
    if source_id == download.CCI_SOURCE_ID:
        available: list[Provider] = [
            CciProvider(
                "ceda",
                (
                    download.CCI_URL_TEMPLATE,
                    download.CCI_ALTERNATE_URL_TEMPLATE,
                ),
            )
        ]
        mirrors = settings.cci_url_mirrors(())
        if mirrors:
            available.append(CciProvider("custom", tuple(mirrors)))
        return _select(available, settings.cci_provider_order())

    if source_id == download.GFC_SOURCE_ID:
        available = [GfcProvider("gcs", (download.GFC_URL_TEMPLATE,))]
        mirrors = settings.gfc_url_mirrors(())
        if mirrors:
            available.append(GfcProvider("custom", tuple(mirrors)))
        return _select(available, settings.gfc_provider_order())

    if source_id == download.MODIS_SOURCE_ID:
        available = [
            ModisStacProvider(
                "planetary_computer",
                stac_urls=(download.PC_STAC_SEARCH_URL,),
                sign_urls=(download.PC_SIGN_URL,),
            )
        ]
        stac_urls = settings.modis_stac_urls(())
        sign_urls = settings.modis_sign_urls(())
        if stac_urls or sign_urls:
            available.append(
                ModisStacProvider("custom", stac_urls, sign_urls)
            )
        available.append(ModisConstructedProvider())
        return _select(available, settings.modis_provider_order())

    raise ValueError(f"неизвестный источник {source_id!r}")


# --------------------------- публичные helpers ---------------------------


def href_candidates(
    source_id: str,
    role: str,
    tile_key: str,
    *,
    years: Iterable[int] | None = None,
    dates: Sequence[str | Mapping[str, Any]] | None = None,
) -> list[list[str]]:
    """Кандидаты URL по провайдерам в порядке env.

    Форма совпадает с :func:`app.core.download.href_candidates`: на каждый
    год/айтем — список URL, где сначала идёт первый провайдер, затем остальные.
    """
    providers = providers_for(source_id)
    groups = [
        provider.href_candidates(role, tile_key, years=years, dates=dates)
        for provider in providers
    ]
    groups = [group for group in groups if group]
    if not groups:
        raise download.DownloadError(
            f"нет провайдеров с URL для источника {source_id!r}"
        )
    result: list[list[str]] = []
    for index in range(min(len(group) for group in groups)):
        urls: list[str] = []
        for group in groups:
            if index < len(group):
                urls.extend(group[index])
        result.append(urls)
    return result


def search_items(
    bbox: Sequence[float],
    date_start: str,
    date_end: str,
    *,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Ищет айтемы MODIS, перебирая провайдеров в порядке env.

    Пустой ответ провайдера — повод попробовать следующего. Если упали все
    провайдеры — :class:`DownloadError` с короткой причиной.
    """
    download.ensure_network_enabled()
    candidates = [
        provider
        for provider in providers_for(download.MODIS_SOURCE_ID)
        if hasattr(provider, "search_items")
    ]
    if not candidates:
        raise download.DownloadError("нет провайдеров STAC для MODIS")

    last_error: download.DownloadError | None = None
    license_error: download.LicenseNotAccepted | None = None
    for provider in candidates:
        try:
            items = provider.search_items(  # type: ignore[attr-defined]
                bbox, date_start, date_end, limit=limit
            )
        except download.LicenseNotAccepted as exc:
            license_error = exc
            continue
        except download.DownloadError as exc:
            last_error = exc
            continue
        if items:
            return items

    if license_error is not None:
        raise license_error
    if last_error is not None:
        raise download.DownloadError(
            f"все провайдеры STAC MODIS недоступны: {last_error}"
        ) from last_error
    return []


def sign(href: str) -> str:
    """Подписывает href, перебирая провайдеров MODIS в порядке env.

    :class:`LicenseNotAccepted` не маскируется под сетевую ошибку: если
    лицензия не принята, перебор бессмыслен и ошибка пробрасывается.
    """
    download.ensure_network_enabled()
    candidates = [
        provider
        for provider in providers_for(download.MODIS_SOURCE_ID)
        if hasattr(provider, "sign")
    ]
    if not candidates:
        raise download.DownloadError("нет провайдеров подписи для MODIS")

    last_error: download.DownloadError | None = None
    license_error: download.LicenseNotAccepted | None = None
    for provider in candidates:
        try:
            return provider.sign(href)  # type: ignore[attr-defined]
        except download.LicenseNotAccepted as exc:
            license_error = exc
            continue
        except download.DownloadError as exc:
            last_error = exc
            continue

    if license_error is not None:
        raise license_error
    if last_error is not None:
        raise download.DownloadError(
            f"все провайдеры подписи MODIS недоступны: {last_error}"
        ) from last_error
    raise download.DownloadError("не удалось подписать URL MODIS")


__all__ = [
    "CciProvider",
    "GfcProvider",
    "ModisConstructedProvider",
    "ModisStacProvider",
    "Provider",
    "href_candidates",
    "providers_for",
    "search_items",
    "sign",
]

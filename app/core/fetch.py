"""Абстракция внешнего источника данных (срез S11).

Реальная загрузка (GFC, Sentinel-2 через STAC) в этом срезе не реализована:
интерфейс :class:`SourceFetcher` и заглушки позволяют подключать новые
источники/контуры без правок кода потребителей. Модуль не делает сетевых
вызовов и не имеет side effect'ов на импорте.

Как подключить источник
-----------------------
* передать ``fetcher`` явно в :func:`app.core.cache.ensure_cached`;
* либо зарегистрировать его один раз через :func:`register_fetcher` — тогда
  ``ensure_cached`` найдёт его по ``source_id``.

Незарегистрированный источник получает :class:`NotConfiguredFetcher`,
который бросает :class:`FetchNotConfigured` с понятным сообщением вместо
попытки сетевого запроса.
"""

from __future__ import annotations

import shutil
from abc import ABC, abstractmethod
from pathlib import Path


class FetchError(RuntimeError):
    """Базовый класс ошибок загрузки источника."""


class FetchNotConfigured(FetchError):
    """Источник не сконфигурирован: реальная загрузка недоступна."""


class SourceFetcher(ABC):
    """Интерфейс источника: готовит файлы версии источника в ``dest_dir``."""

    @abstractmethod
    def fetch(
        self,
        source_id: str,
        aoi_id: str,
        version: str,
        dest_dir: str | Path,
    ) -> list[Path]:
        """Складывает файлы версии источника в ``dest_dir`` и возвращает их пути.

        Реализация не должна выходить за пределы ``dest_dir``: кэш считает
        путями только файлы внутри каталога версии.
        """


class NotConfiguredFetcher(SourceFetcher):
    """Заглушка для источников без интеграции: только понятная ошибка."""

    def __init__(self, reason: str | None = None) -> None:
        self.reason = reason

    def fetch(
        self,
        source_id: str,
        aoi_id: str,
        version: str,
        dest_dir: str | Path,
    ) -> list[Path]:
        """Всегда бросает :class:`FetchNotConfigured`, сеть не трогает."""
        detail = self.reason or (
            "реальная загрузка источника не реализована (нет интеграции со STAC/GFC); "
            "передайте fetcher в ensure_cached или зарегистрируйте его через register_fetcher"
        )
        raise FetchNotConfigured(
            f"источник {source_id!r} (AOI {aoi_id!r}, версия {version!r}): {detail}"
        )


class StubFetcher(SourceFetcher):
    """Локальная заглушка источника: копирует каталог или создаёт файл.

    Если задан существующий ``source_dir``, его файлы копируются в ``dest_dir``
    с сохранением относительных путей. Если каталога нет или он пуст,
    создаётся один файл-заглушка — этого достаточно, чтобы кэш стал валидным.
    Вызовы записываются в ``calls``, чтобы тесты могли проверить, что при
    попадании в кэш fetcher не вызывается.
    """

    def __init__(
        self,
        source_dir: str | Path | None = None,
        *,
        placeholder_name: str = "stub.txt",
        placeholder_bytes: bytes = b"stub-source\n",
    ) -> None:
        self.source_dir = Path(source_dir) if source_dir is not None else None
        self.placeholder_name = placeholder_name
        self.placeholder_bytes = placeholder_bytes
        # История вызовов: (source_id, aoi_id, version).
        self.calls: list[tuple[str, str, str]] = []

    @property
    def call_count(self) -> int:
        """Сколько раз вызывался ``fetch``."""
        return len(self.calls)

    def fetch(
        self,
        source_id: str,
        aoi_id: str,
        version: str,
        dest_dir: str | Path,
    ) -> list[Path]:
        """Копирует локальные файлы источника (или создаёт заглушку)."""
        self.calls.append((source_id, aoi_id, version))
        dest = Path(dest_dir)
        dest.mkdir(parents=True, exist_ok=True)

        sources: list[Path] = []
        if self.source_dir is not None and self.source_dir.is_dir():
            sources = sorted(p for p in self.source_dir.rglob("*") if p.is_file())

        if not sources:
            target = dest / self.placeholder_name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(self.placeholder_bytes)
            return [target]

        produced: list[Path] = []
        for src in sources:
            target = dest / src.relative_to(self.source_dir)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, target)
            produced.append(target)
        return produced


# Реестр источников: source_id -> fetcher. Заполняется явно, пуст по умолчанию.
_FETCHERS: dict[str, SourceFetcher] = {}


def _check_fetcher(fetcher: object) -> SourceFetcher:
    """Проверяет, что объект пригоден как источник (есть вызываемый ``fetch``)."""
    if not callable(getattr(fetcher, "fetch", None)):
        raise TypeError(
            f"fetcher должен реализовывать fetch(source_id, aoi_id, version, dest_dir), "
            f"получено: {type(fetcher).__name__}"
        )
    return fetcher  # type: ignore[return-value]


def register_fetcher(source_id: str, fetcher: SourceFetcher) -> None:
    """Регистрирует fetcher для ``source_id`` (перезаписывает прежний)."""
    _FETCHERS[str(source_id)] = _check_fetcher(fetcher)


def unregister_fetcher(source_id: str) -> None:
    """Убирает регистрацию источника (если её нет — ничего не делает)."""
    _FETCHERS.pop(str(source_id), None)


def get_fetcher(source_id: str) -> SourceFetcher | None:
    """Возвращает зарегистрированный fetcher или ``None``."""
    return _FETCHERS.get(str(source_id))


def resolve_fetcher(
    source_id: str,
    fetcher: SourceFetcher | None = None,
) -> SourceFetcher:
    """Выбирает fetcher: явный аргумент, затем реестр, затем заглушка-ошибка."""
    if fetcher is not None:
        return _check_fetcher(fetcher)
    registered = get_fetcher(source_id)
    if registered is not None:
        return registered
    return NotConfiguredFetcher()

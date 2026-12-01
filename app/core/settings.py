"""Минимальные настройки сетевого слоя из переменных окружения (E2a).

Модуль намеренно не использует pydantic и не кэширует значения: каждое
обращение читает ``os.environ`` заново. Так тесты могут переопределять
флаги через ``monkeypatch.setenv`` без перезапуска процесса, а продовый код
получает актуальную конфигурацию.

Переменные окружения
--------------------
* ``DOWNLOAD_ENABLED`` — ``1``/``0`` (по умолчанию ``0``): разрешены ли
  сетевые вызовы. ``0`` полностью отключает загрузку (см.
  :mod:`app.core.download`). Включайте явно: по умолчанию сервис офлайновый.
* ``CCI_LICENSE_ACCEPTED`` — ``1``/``0`` (по умолчанию ``0``): согласие
  пользователя с лицензией ESA CCI Biomass. ``0`` отключает загрузку CCI;
  принимайте лицензию осознанно, а не по умолчанию.
* ``DOWNLOAD_TIMEOUT`` — таймаут HTTP/TIFF-запросов в секундах
  (по умолчанию ``60``).
* ``FRAGMENTS_DIR`` — корень фрагментов растров (по умолчанию
  ``var/fragments``).
* ``REQUESTS_DIR`` — корень материализованных окон под запросы
  (по умолчанию ``var/requests``).
* ``REMOTE_MAX_AREA_HA`` — максимальная площадь одной синтетической части
  вне AOI, га (по умолчанию ``20000``). Больше — доменная ошибка, а не 500.
* ``REMOTE_MAX_PARTS`` — максимальное число частей «остатка» запроса вне AOI
  (по умолчанию ``4``). Больше — доменная ошибка, конвейер не запускается.
* ``REMOTE_CACHE_TTL_DAYS`` — срок хранения подкаталогов ``REQUESTS_DIR``,
  дни (по умолчанию ``14``). Старше — удаляются best-effort при подготовке.
* ``CCI_URL_MIRRORS``/``GFC_URL_MIRRORS`` — URL-шаблоны зеркал (через
  запятую). ``MODIS_STAC_URLS``/``MODIS_SIGN_URLS`` — конечные точки
  STAC-поиска и подписи MODIS. При сбое источника пробуется следующая.
"""

from __future__ import annotations

import os
from pathlib import Path

# Корень репозитория: app/core/settings.py -> parents[2].
_REPO_ROOT = Path(__file__).resolve().parents[2]

# Имена переменных окружения.
DOWNLOAD_ENABLED_ENV = "DOWNLOAD_ENABLED"
CCI_LICENSE_ACCEPTED_ENV = "CCI_LICENSE_ACCEPTED"
DOWNLOAD_TIMEOUT_ENV = "DOWNLOAD_TIMEOUT"
FRAGMENTS_DIR_ENV = "FRAGMENTS_DIR"
REQUESTS_DIR_ENV = "REQUESTS_DIR"
REMOTE_MAX_AREA_HA_ENV = "REMOTE_MAX_AREA_HA"
REMOTE_MAX_PARTS_ENV = "REMOTE_MAX_PARTS"
REMOTE_CACHE_TTL_DAYS_ENV = "REMOTE_CACHE_TTL_DAYS"
# Зеркала источников (через запятую): URL-шаблоны CCI/GFC и STAC/подпись MODIS.
CCI_URL_MIRRORS_ENV = "CCI_URL_MIRRORS"
GFC_URL_MIRRORS_ENV = "GFC_URL_MIRRORS"
MODIS_STAC_URLS_ENV = "MODIS_STAC_URLS"
MODIS_SIGN_URLS_ENV = "MODIS_SIGN_URLS"

# Значения по умолчанию.
DEFAULT_DOWNLOAD_TIMEOUT = 60.0
DEFAULT_FRAGMENTS_DIR = _REPO_ROOT / "var" / "fragments"
DEFAULT_REQUESTS_DIR = _REPO_ROOT / "var" / "requests"
DEFAULT_REMOTE_MAX_AREA_HA = 20000.0
DEFAULT_REMOTE_MAX_PARTS = 4
DEFAULT_REMOTE_CACHE_TTL_DAYS = 14.0

# Строки, означающие «ложь» в boolean-флагах (без учёта регистра).
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})


def _env_flag(name: str, default: bool) -> bool:
    """Boolean-флаг из env: пустая строка/отсутствие -> ``default``."""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() not in _FALSE_VALUES


def download_enabled() -> bool:
    """Разрешены ли сетевые вызовы (``DOWNLOAD_ENABLED``, по умолчанию нет)."""
    return _env_flag(DOWNLOAD_ENABLED_ENV, False)


def cci_license_accepted() -> bool:
    """Принята ли лицензия CCI (``CCI_LICENSE_ACCEPTED``, по умолчанию нет)."""
    return _env_flag(CCI_LICENSE_ACCEPTED_ENV, False)


def download_timeout() -> float:
    """Таймаут сетевых операций в секундах (положительное число)."""
    raw = os.environ.get(DOWNLOAD_TIMEOUT_ENV)
    if raw is None or raw.strip() == "":
        return DEFAULT_DOWNLOAD_TIMEOUT
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_DOWNLOAD_TIMEOUT
    return value if value > 0 else DEFAULT_DOWNLOAD_TIMEOUT


def _env_positive_float(name: str, default: float) -> float:
    """Положительное число из env; пустое/битое/неположительное -> ``default``."""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _env_positive_int(name: str, default: int) -> int:
    """Целое положительное число из env; иначе ``default``."""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def remote_max_area_ha() -> float:
    """Максимальная площадь одной части вне AOI, га (``REMOTE_MAX_AREA_HA``)."""
    return _env_positive_float(REMOTE_MAX_AREA_HA_ENV, DEFAULT_REMOTE_MAX_AREA_HA)


def remote_max_parts() -> int:
    """Максимальное число частей «остатка» вне AOI (``REMOTE_MAX_PARTS``)."""
    return _env_positive_int(REMOTE_MAX_PARTS_ENV, DEFAULT_REMOTE_MAX_PARTS)


def remote_cache_ttl_days() -> float:
    """Срок хранения каталогов ``REQUESTS_DIR``, дни (``REMOTE_CACHE_TTL_DAYS``)."""
    return _env_positive_float(
        REMOTE_CACHE_TTL_DAYS_ENV, DEFAULT_REMOTE_CACHE_TTL_DAYS
    )


def _env_path(name: str, default: Path) -> Path:
    """Путь из env (после ``~``/переменных); пустое значение -> ``default``."""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return Path(os.path.expanduser(raw.strip()))


def env_list(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    """Список значений из env через запятую; пусто -> ``default``."""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    values = tuple(part.strip() for part in raw.split(",") if part.strip())
    return values or default


def cci_url_mirrors(default: tuple[str, ...]) -> tuple[str, ...]:
    """Зеркала URL CCI (``CCI_URL_MIRRORS``) в порядке приоритета."""
    return env_list(CCI_URL_MIRRORS_ENV, default)


def gfc_url_mirrors(default: tuple[str, ...]) -> tuple[str, ...]:
    """Зеркала URL GFC (``GFC_URL_MIRRORS``) в порядке приоритета."""
    return env_list(GFC_URL_MIRRORS_ENV, default)


def modis_stac_urls(default: tuple[str, ...]) -> tuple[str, ...]:
    """Конечные точки STAC для MODIS (``MODIS_STAC_URLS``)."""
    return env_list(MODIS_STAC_URLS_ENV, default)


def modis_sign_urls(default: tuple[str, ...]) -> tuple[str, ...]:
    """Конечные точки подписи MODIS (``MODIS_SIGN_URLS``)."""
    return env_list(MODIS_SIGN_URLS_ENV, default)


def fragments_dir() -> Path:
    """Корень каталога фрагментов (``FRAGMENTS_DIR`` или ``var/fragments``)."""
    return _env_path(FRAGMENTS_DIR_ENV, DEFAULT_FRAGMENTS_DIR)


def requests_dir() -> Path:
    """Корень материализованных окон (``REQUESTS_DIR`` или ``var/requests``)."""
    return _env_path(REQUESTS_DIR_ENV, DEFAULT_REQUESTS_DIR)


__all__ = [
    "CCI_LICENSE_ACCEPTED_ENV",
    "CCI_URL_MIRRORS_ENV",
    "DEFAULT_DOWNLOAD_TIMEOUT",
    "DEFAULT_FRAGMENTS_DIR",
    "DEFAULT_REMOTE_CACHE_TTL_DAYS",
    "DEFAULT_REMOTE_MAX_AREA_HA",
    "DEFAULT_REMOTE_MAX_PARTS",
    "DEFAULT_REQUESTS_DIR",
    "DOWNLOAD_ENABLED_ENV",
    "DOWNLOAD_TIMEOUT_ENV",
    "FRAGMENTS_DIR_ENV",
    "GFC_URL_MIRRORS_ENV",
    "MODIS_SIGN_URLS_ENV",
    "MODIS_STAC_URLS_ENV",
    "REMOTE_CACHE_TTL_DAYS_ENV",
    "REMOTE_MAX_AREA_HA_ENV",
    "REMOTE_MAX_PARTS_ENV",
    "REQUESTS_DIR_ENV",
    "cci_license_accepted",
    "cci_url_mirrors",
    "download_enabled",
    "download_timeout",
    "env_list",
    "fragments_dir",
    "gfc_url_mirrors",
    "modis_sign_urls",
    "modis_stac_urls",
    "remote_cache_ttl_days",
    "remote_max_area_ha",
    "remote_max_parts",
    "requests_dir",
]
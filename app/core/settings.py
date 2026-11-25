"""Минимальные настройки сетевого слоя из переменных окружения (E2a).

Модуль намеренно не использует pydantic и не кэширует значения: каждое
обращение читает ``os.environ`` заново. Так тесты могут переопределять
флаги через ``monkeypatch.setenv`` без перезапуска процесса, а продовый код
получает актуальную конфигурацию.

Переменные окружения
--------------------
* ``DOWNLOAD_ENABLED`` — ``1``/``0`` (по умолчанию ``1``): разрешены ли
  сетевые вызовы. ``0`` полностью отключает загрузку (см.
  :mod:`app.core.download`).
* ``CCI_LICENSE_ACCEPTED`` — ``1``/``0`` (по умолчанию ``1``): согласие
  пользователя с лицензией ESA CCI Biomass. ``0`` отключает загрузку CCI.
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
    """Разрешены ли сетевые вызовы (``DOWNLOAD_ENABLED``, по умолчанию да)."""
    return _env_flag(DOWNLOAD_ENABLED_ENV, True)


def cci_license_accepted() -> bool:
    """Принята ли лицензия CCI (``CCI_LICENSE_ACCEPTED``, по умолчанию да)."""
    return _env_flag(CCI_LICENSE_ACCEPTED_ENV, True)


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


def fragments_dir() -> Path:
    """Корень каталога фрагментов (``FRAGMENTS_DIR`` или ``var/fragments``)."""
    return _env_path(FRAGMENTS_DIR_ENV, DEFAULT_FRAGMENTS_DIR)


def requests_dir() -> Path:
    """Корень материализованных окон (``REQUESTS_DIR`` или ``var/requests``)."""
    return _env_path(REQUESTS_DIR_ENV, DEFAULT_REQUESTS_DIR)


__all__ = [
    "CCI_LICENSE_ACCEPTED_ENV",
    "DEFAULT_DOWNLOAD_TIMEOUT",
    "DEFAULT_FRAGMENTS_DIR",
    "DEFAULT_REMOTE_CACHE_TTL_DAYS",
    "DEFAULT_REMOTE_MAX_AREA_HA",
    "DEFAULT_REMOTE_MAX_PARTS",
    "DEFAULT_REQUESTS_DIR",
    "DOWNLOAD_ENABLED_ENV",
    "DOWNLOAD_TIMEOUT_ENV",
    "FRAGMENTS_DIR_ENV",
    "REMOTE_CACHE_TTL_DAYS_ENV",
    "REMOTE_MAX_AREA_HA_ENV",
    "REMOTE_MAX_PARTS_ENV",
    "REQUESTS_DIR_ENV",
    "cci_license_accepted",
    "download_enabled",
    "download_timeout",
    "fragments_dir",
    "remote_cache_ttl_days",
    "remote_max_area_ha",
    "remote_max_parts",
    "requests_dir",
]
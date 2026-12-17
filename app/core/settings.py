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
* ``DOWNLOAD_MAX_ATTEMPTS`` — число попыток открыть/прочитать удалённый
  растр при 5xx/сетевых сбоях (по умолчанию ``3``).
* ``DOWNLOAD_RETRY_DELAY`` — базовая пауза перед повтором, секунды
  (по умолчанию ``1``; растёт экспоненциально).
* ``DOWNLOAD_PARALLELISM`` — число потоков для параллельной загрузки лет
  CCI (по умолчанию ``3``; ``1`` — последовательно).
* ``REQUESTS_DIR`` — корень материализованных окон под запросы
  (по умолчанию ``var/requests``).
* ``REMOTE_MAX_AREA_HA`` — максимальная площадь одной синтетической части
  вне AOI, га (по умолчанию ``20000``). Больше — доменная ошибка, а не 500.
* ``REMOTE_MAX_PARTS`` — максимальное число частей «остатка» запроса вне AOI
  (по умолчанию ``4``). Больше — доменная ошибка, конвейер не запускается.
* ``REMOTE_MAX_TILES`` — максимум тайлов на продукт в одном расчёте
  (по умолчанию ``64``), защита от гигантских мозаик.
* ``REMOTE_MAX_AREA_HA_ASYNC``/``REMOTE_MAX_PARTS_ASYNC``/
  ``REMOTE_MAX_TILES_ASYNC`` — лимиты для ``POST /calculate/async`` и
  воркера (по умолчанию больше синхронных).
* ``REMOTE_CACHE_TTL_DAYS`` — срок хранения подкаталогов ``REQUESTS_DIR``,
  дни (по умолчанию ``14``). Старше — удаляются best-effort при подготовке.
* ``JOB_WORKER_ENABLED`` — ``1``/``0`` (по умолчанию ``1``): in-process
  воркер асинхронных заданий ``POST /calculate/async``.
* ``JOB_POLL_SECONDS`` — пауза между опросами очереди заданий, секунды
  (по умолчанию ``5``).
* ``JOB_SHUTDOWN_TIMEOUT`` — сколько секунд ждать остановки воркера заданий
  при завершении приложения (по умолчанию ``30``).
* ``HISTORY_RETENTION_DAYS`` — глубина хранения истории расчётов и заданий,
  дни (по умолчанию ``30``; ``0`` — retention выключен).
* ``SESSION_TTL_SECONDS``/``SESSION_COOKIE_SECURE``/``SESSION_SECRET`` —
  анонимная сессия: срок, флаг ``Secure`` и секрет подписи cookie; пустой
  ``SESSION_SECRET`` означает файл ``var/session_secret`` (создаётся сам).
* ``API_AUTH_USER``/``API_AUTH_PASSWORD`` — необязательная HTTP Basic
  аутентификация всех маршрутов кроме ``/health`` (пусто — выключена).
* ``MAX_CONCURRENT_SYNC_CALCULATIONS`` — предел одновременных синхронных
  ``POST /calculate`` (по умолчанию ``2``); лишние получают ``429``.
* ``MAX_QUEUED_JOBS``/``MAX_QUEUED_JOBS_PER_SESSION`` — лимиты активных
  async-заданий (глобально и на сессию).
* ``CCI_URL_MIRRORS``/``GFC_URL_MIRRORS`` — URL-шаблоны зеркал (через
  запятую). ``MODIS_STAC_URLS``/``MODIS_SIGN_URLS`` — конечные точки
  STAC-поиска и подписи MODIS. При сбое источника пробуется следующая.
* ``CCI_PROVIDER_ORDER``/``GFC_PROVIDER_ORDER``/``MODIS_PROVIDER_ORDER`` —
  порядок провайдеров-агрегаторов через запятую (E2). По умолчанию основной
  провайдер, затем ``custom`` (зеркала из ``*_MIRRORS``/``MODIS_*_URLS``),
  для MODIS — ещё и конструируемый URL как резерв.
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
DOWNLOAD_MAX_ATTEMPTS_ENV = "DOWNLOAD_MAX_ATTEMPTS"
DOWNLOAD_RETRY_DELAY_ENV = "DOWNLOAD_RETRY_DELAY"
DOWNLOAD_PARALLELISM_ENV = "DOWNLOAD_PARALLELISM"
REQUESTS_DIR_ENV = "REQUESTS_DIR"
REMOTE_MAX_AREA_HA_ENV = "REMOTE_MAX_AREA_HA"
REMOTE_MAX_PARTS_ENV = "REMOTE_MAX_PARTS"
REMOTE_MAX_TILES_ENV = "REMOTE_MAX_TILES"
REMOTE_MAX_AREA_HA_ASYNC_ENV = "REMOTE_MAX_AREA_HA_ASYNC"
REMOTE_MAX_PARTS_ASYNC_ENV = "REMOTE_MAX_PARTS_ASYNC"
REMOTE_MAX_TILES_ASYNC_ENV = "REMOTE_MAX_TILES_ASYNC"
REMOTE_CACHE_TTL_DAYS_ENV = "REMOTE_CACHE_TTL_DAYS"
# Зеркала источников (через запятую): URL-шаблоны CCI/GFC и STAC/подпись MODIS.
CCI_URL_MIRRORS_ENV = "CCI_URL_MIRRORS"
GFC_URL_MIRRORS_ENV = "GFC_URL_MIRRORS"
MODIS_STAC_URLS_ENV = "MODIS_STAC_URLS"
MODIS_SIGN_URLS_ENV = "MODIS_SIGN_URLS"
# Порядок провайдеров-агрегаторов источников (E2).
CCI_PROVIDER_ORDER_ENV = "CCI_PROVIDER_ORDER"
GFC_PROVIDER_ORDER_ENV = "GFC_PROVIDER_ORDER"
MODIS_PROVIDER_ORDER_ENV = "MODIS_PROVIDER_ORDER"
# In-process воркер асинхронных заданий (E4).
JOB_WORKER_ENABLED_ENV = "JOB_WORKER_ENABLED"
JOB_POLL_SECONDS_ENV = "JOB_POLL_SECONDS"
JOB_SHUTDOWN_TIMEOUT_ENV = "JOB_SHUTDOWN_TIMEOUT"
# Глубина хранения истории расчётов/заданий (retention).
HISTORY_RETENTION_DAYS_ENV = "HISTORY_RETENTION_DAYS"
# Анонимная браузерная сессия: срок cookie, флаг Secure и секрет подписи.
SESSION_TTL_SECONDS_ENV = "SESSION_TTL_SECONDS"
SESSION_COOKIE_SECURE_ENV = "SESSION_COOKIE_SECURE"
SESSION_SECRET_ENV = "SESSION_SECRET"
# Лимиты очереди async-заданий.
MAX_QUEUED_JOBS_ENV = "MAX_QUEUED_JOBS"
MAX_QUEUED_JOBS_PER_SESSION_ENV = "MAX_QUEUED_JOBS_PER_SESSION"
# Необязательная HTTP Basic аутентификация API (кроме /health).
API_AUTH_USER_ENV = "API_AUTH_USER"
API_AUTH_PASSWORD_ENV = "API_AUTH_PASSWORD"
# Предел одновременных синхронных POST /calculate.
MAX_CONCURRENT_SYNC_CALCULATIONS_ENV = "MAX_CONCURRENT_SYNC_CALCULATIONS"

# Порядок провайдеров по умолчанию: основной агрегатор, затем custom-зеркала.
DEFAULT_CCI_PROVIDER_ORDER = ("ceda", "custom")
DEFAULT_GFC_PROVIDER_ORDER = ("gcs", "custom")
DEFAULT_MODIS_PROVIDER_ORDER = ("planetary_computer", "custom", "constructed")

# Значения по умолчанию.
DEFAULT_DOWNLOAD_TIMEOUT = 60.0
DEFAULT_DOWNLOAD_MAX_ATTEMPTS = 3
DEFAULT_DOWNLOAD_RETRY_DELAY = 1.0
DEFAULT_DOWNLOAD_PARALLELISM = 3
DEFAULT_REQUESTS_DIR = _REPO_ROOT / "var" / "requests"
DEFAULT_REMOTE_MAX_AREA_HA = 20000.0
DEFAULT_REMOTE_MAX_PARTS = 4
DEFAULT_REMOTE_MAX_TILES = 64
# Асинхронные задания рассчитаны на крупные полигоны: лимиты выше.
DEFAULT_REMOTE_MAX_AREA_HA_ASYNC = 200_000.0
DEFAULT_REMOTE_MAX_PARTS_ASYNC = 16
DEFAULT_REMOTE_MAX_TILES_ASYNC = 256
DEFAULT_REMOTE_CACHE_TTL_DAYS = 14.0
# Пауза между опросами очереди заданий, секунды.
DEFAULT_JOB_POLL_SECONDS = 5.0
# Ожидание остановки воркера заданий при завершении приложения, секунды.
DEFAULT_JOB_SHUTDOWN_TIMEOUT = 30.0
# Глубина хранения истории по умолчанию: 30 дней (0 отключает retention).
DEFAULT_HISTORY_RETENTION_DAYS = 30
# Время жизни анонимной сессии, секунды (24 часа).
DEFAULT_SESSION_TTL_SECONDS = 86400
# Лимиты очереди async-заданий (глобально и на сессию).
DEFAULT_MAX_QUEUED_JOBS = 50
DEFAULT_MAX_QUEUED_JOBS_PER_SESSION = 5
DEFAULT_MAX_CONCURRENT_SYNC_CALCULATIONS = 2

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


def download_max_attempts() -> int:
    """Число попыток сетевого открытия/чтения растра (``DOWNLOAD_MAX_ATTEMPTS``)."""
    return _env_positive_int(
        DOWNLOAD_MAX_ATTEMPTS_ENV, DEFAULT_DOWNLOAD_MAX_ATTEMPTS
    )


def download_retry_delay() -> float:
    """Базовая пауза перед повтором загрузки, секунды (``DOWNLOAD_RETRY_DELAY``)."""
    return _env_positive_float(
        DOWNLOAD_RETRY_DELAY_ENV, DEFAULT_DOWNLOAD_RETRY_DELAY
    )


def download_parallelism() -> int:
    """Число потоков загрузки лет CCI (``DOWNLOAD_PARALLELISM``)."""
    return _env_positive_int(
        DOWNLOAD_PARALLELISM_ENV, DEFAULT_DOWNLOAD_PARALLELISM
    )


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


def remote_max_tiles() -> int:
    """Максимум тайлов на продукт в одном расчёте (``REMOTE_MAX_TILES``)."""
    return _env_positive_int(REMOTE_MAX_TILES_ENV, DEFAULT_REMOTE_MAX_TILES)


def remote_max_area_ha_async() -> float:
    """Максимальная площадь части для async-задания (``REMOTE_MAX_AREA_HA_ASYNC``)."""
    return _env_positive_float(
        REMOTE_MAX_AREA_HA_ASYNC_ENV, DEFAULT_REMOTE_MAX_AREA_HA_ASYNC
    )


def remote_max_parts_async() -> int:
    """Максимум частей остатка для async-задания (``REMOTE_MAX_PARTS_ASYNC``)."""
    return _env_positive_int(
        REMOTE_MAX_PARTS_ASYNC_ENV, DEFAULT_REMOTE_MAX_PARTS_ASYNC
    )


def remote_max_tiles_async() -> int:
    """Максимум тайлов на продукт для async-задания (``REMOTE_MAX_TILES_ASYNC``)."""
    return _env_positive_int(
        REMOTE_MAX_TILES_ASYNC_ENV, DEFAULT_REMOTE_MAX_TILES_ASYNC
    )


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


def cci_provider_order() -> tuple[str, ...]:
    """Порядок провайдеров CCI (``CCI_PROVIDER_ORDER``)."""
    return env_list(CCI_PROVIDER_ORDER_ENV, DEFAULT_CCI_PROVIDER_ORDER)


def gfc_provider_order() -> tuple[str, ...]:
    """Порядок провайдеров GFC (``GFC_PROVIDER_ORDER``)."""
    return env_list(GFC_PROVIDER_ORDER_ENV, DEFAULT_GFC_PROVIDER_ORDER)


def modis_provider_order() -> tuple[str, ...]:
    """Порядок провайдеров MODIS (``MODIS_PROVIDER_ORDER``)."""
    return env_list(MODIS_PROVIDER_ORDER_ENV, DEFAULT_MODIS_PROVIDER_ORDER)


def requests_dir() -> Path:
    """Корень материализованных окон (``REQUESTS_DIR`` или ``var/requests``)."""
    return _env_path(REQUESTS_DIR_ENV, DEFAULT_REQUESTS_DIR)


def job_worker_enabled() -> bool:
    """Запускать ли in-process воркер заданий (``JOB_WORKER_ENABLED``, по умолчанию да)."""
    return _env_flag(JOB_WORKER_ENABLED_ENV, True)


def job_poll_seconds() -> float:
    """Пауза между опросами очереди, секунды (``JOB_POLL_SECONDS``)."""
    return _env_positive_float(JOB_POLL_SECONDS_ENV, DEFAULT_JOB_POLL_SECONDS)


def job_shutdown_timeout() -> float:
    """Ожидание остановки воркера при завершении, секунды (``JOB_SHUTDOWN_TIMEOUT``)."""
    return _env_positive_float(
        JOB_SHUTDOWN_TIMEOUT_ENV, DEFAULT_JOB_SHUTDOWN_TIMEOUT
    )


def history_retention_days() -> int:
    """Глубина хранения истории, дни (``HISTORY_RETENTION_DAYS``; 0 — выкл.).

    0 отключает retention. Отсутствующее/битое/отрицательное значение даёт
    значение по умолчанию.
    """
    raw = os.environ.get(HISTORY_RETENTION_DAYS_ENV)
    if raw is None or raw.strip() == "":
        return DEFAULT_HISTORY_RETENTION_DAYS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_HISTORY_RETENTION_DAYS
    if value == 0:
        return 0
    return value if value > 0 else DEFAULT_HISTORY_RETENTION_DAYS


def session_ttl_seconds() -> int:
    """Время жизни анонимной сессии в секундах."""
    return _env_positive_int(SESSION_TTL_SECONDS_ENV, DEFAULT_SESSION_TTL_SECONDS)


def session_cookie_secure() -> bool:
    """Ставить ли cookie сессии с флагом Secure (для HTTPS)."""
    return _env_flag(SESSION_COOKIE_SECURE_ENV, False)


def session_secret() -> str:
    """Секрет подписи cookie сессии (``SESSION_SECRET``; пусто — файл var)."""
    raw = os.environ.get(SESSION_SECRET_ENV)
    return raw.strip() if raw else ""


def max_queued_jobs() -> int:
    """Глобальный лимит queued/running заданий (``MAX_QUEUED_JOBS``)."""
    return _env_positive_int(MAX_QUEUED_JOBS_ENV, DEFAULT_MAX_QUEUED_JOBS)


def max_queued_jobs_per_session() -> int:
    """Лимит queued/running заданий на сессию."""
    return _env_positive_int(
        MAX_QUEUED_JOBS_PER_SESSION_ENV, DEFAULT_MAX_QUEUED_JOBS_PER_SESSION
    )


def api_auth_user() -> str:
    """Пользователь HTTP Basic аутентификации (``API_AUTH_USER``; пусто — выкл.)."""
    return os.environ.get(API_AUTH_USER_ENV, "").strip()


def api_auth_password() -> str:
    """Пароль HTTP Basic аутентификации (``API_AUTH_PASSWORD``)."""
    return os.environ.get(API_AUTH_PASSWORD_ENV, "")


def max_concurrent_sync_calculations() -> int:
    """Предел одновременных синхронных расчётов (``MAX_CONCURRENT_SYNC_CALCULATIONS``)."""
    return _env_positive_int(
        MAX_CONCURRENT_SYNC_CALCULATIONS_ENV,
        DEFAULT_MAX_CONCURRENT_SYNC_CALCULATIONS,
    )


__all__ = [
    "API_AUTH_PASSWORD_ENV",
    "API_AUTH_USER_ENV",
    "CCI_LICENSE_ACCEPTED_ENV",
    "CCI_PROVIDER_ORDER_ENV",
    "CCI_URL_MIRRORS_ENV",
    "DEFAULT_CCI_PROVIDER_ORDER",
    "DEFAULT_DOWNLOAD_MAX_ATTEMPTS",
    "DEFAULT_DOWNLOAD_PARALLELISM",
    "DEFAULT_DOWNLOAD_RETRY_DELAY",
    "DEFAULT_DOWNLOAD_TIMEOUT",
    "DEFAULT_GFC_PROVIDER_ORDER",
    "DEFAULT_HISTORY_RETENTION_DAYS",
    "DEFAULT_JOB_POLL_SECONDS",
    "DEFAULT_JOB_SHUTDOWN_TIMEOUT",
    "DEFAULT_MODIS_PROVIDER_ORDER",
    "DEFAULT_REMOTE_CACHE_TTL_DAYS",
    "DEFAULT_REMOTE_MAX_AREA_HA",
    "DEFAULT_REMOTE_MAX_PARTS",
    "DEFAULT_MAX_QUEUED_JOBS",
    "DEFAULT_MAX_QUEUED_JOBS_PER_SESSION",
    "DEFAULT_REQUESTS_DIR",
    "DEFAULT_SESSION_TTL_SECONDS",
    "DOWNLOAD_ENABLED_ENV",
    "MAX_CONCURRENT_SYNC_CALCULATIONS_ENV",
    "MAX_QUEUED_JOBS_ENV",
    "MAX_QUEUED_JOBS_PER_SESSION_ENV",
    "SESSION_COOKIE_SECURE_ENV",
    "SESSION_SECRET_ENV",
    "SESSION_TTL_SECONDS_ENV",
    "DOWNLOAD_MAX_ATTEMPTS_ENV",
    "DOWNLOAD_PARALLELISM_ENV",
    "DOWNLOAD_RETRY_DELAY_ENV",
    "DOWNLOAD_TIMEOUT_ENV",
    "GFC_PROVIDER_ORDER_ENV",
    "GFC_URL_MIRRORS_ENV",
    "HISTORY_RETENTION_DAYS_ENV",
    "JOB_POLL_SECONDS_ENV",
    "JOB_SHUTDOWN_TIMEOUT_ENV",
    "JOB_WORKER_ENABLED_ENV",
    "MODIS_PROVIDER_ORDER_ENV",
    "MODIS_SIGN_URLS_ENV",
    "MODIS_STAC_URLS_ENV",
    "REMOTE_CACHE_TTL_DAYS_ENV",
    "REMOTE_MAX_AREA_HA_ASYNC_ENV",
    "REMOTE_MAX_AREA_HA_ENV",
    "REMOTE_MAX_PARTS_ASYNC_ENV",
    "REMOTE_MAX_PARTS_ENV",
    "REMOTE_MAX_TILES_ASYNC_ENV",
    "REMOTE_MAX_TILES_ENV",
    "REQUESTS_DIR_ENV",
    "cci_license_accepted",
    "cci_provider_order",
    "cci_url_mirrors",
    "download_enabled",
    "download_max_attempts",
    "download_parallelism",
    "download_retry_delay",
    "download_timeout",
    "env_list",
    "gfc_provider_order",
    "gfc_url_mirrors",
    "history_retention_days",
    "job_poll_seconds",
    "job_shutdown_timeout",
    "job_worker_enabled",
    "api_auth_password",
    "api_auth_user",
    "max_concurrent_sync_calculations",
    "max_queued_jobs",
    "max_queued_jobs_per_session",
    "modis_provider_order",
    "modis_sign_urls",
    "modis_stac_urls",
    "remote_cache_ttl_days",
    "remote_max_area_ha",
    "remote_max_area_ha_async",
    "remote_max_parts",
    "remote_max_parts_async",
    "remote_max_tiles",
    "remote_max_tiles_async",
    "requests_dir",
    "session_cookie_secure",
    "session_secret",
    "session_ttl_seconds",
]
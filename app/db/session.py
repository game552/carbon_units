"""Создание движка и фабрики сессий SQLAlchemy (срез S9).

Правила:
- URL БД берётся из переменной окружения ``DATABASE_URL`` (приоритетнее);
- по умолчанию — рантайм-файл ``var/app.db`` в корне репозитория;
- in-memory SQLite (``sqlite://``, ``sqlite:///:memory:``, ``sqlite+pysqlite://``)
  распознаётся через :func:`sqlalchemy.engine.make_url` и работает на StaticPool;
- каталог файловой БД создаётся лениво — при создании движка;
- импорт модуля не создаёт ни соединений, ни файлов БД — только явные вызовы.
"""

from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

# Переменная окружения с URL базы данных.
DATABASE_URL_ENV = "DATABASE_URL"

# Маркеры корня репозитория: файл конфигурации Alembic и каталог слоя БД.
_ROOT_MARKERS = ("alembic.ini",)


def _find_project_root() -> Path:
    """Корень репозитория: вверх от cwd, иначе — от расположения модуля.

    Сначала ищем маркеры проекта вверх от текущего каталога (обычный запуск из
    корня репозитория), затем — от каталога модуля (запуск из другого cwd).
    """
    module_root = Path(__file__).resolve().parents[2]
    for base in (Path.cwd(), module_root):
        for candidate in (base, *base.parents):
            if all((candidate / marker).is_file() for marker in _ROOT_MARKERS):
                if (candidate / "app" / "db").is_dir():
                    return candidate
    return module_root


# Корень проекта и путь к рантайм-БД по умолчанию (вне каталога данных app/data).
ROOT = _find_project_root()
RUNTIME_DIR = ROOT / "var"
DEFAULT_DB_PATH = RUNTIME_DIR / "app.db"

# Кэш движка/фабрики по умолчанию. Создаётся лениво.
_default_engine: Engine | None = None
_default_session_factory: sessionmaker[Session] | None = None


def get_database_url() -> str:
    """URL БД из окружения или путь по умолчанию (боевой файл не создаётся)."""
    url = os.environ.get(DATABASE_URL_ENV)
    if url:
        return url
    return f"sqlite:///{DEFAULT_DB_PATH.as_posix()}"


def is_memory_url(url: str) -> bool:
    """URL указывает на in-memory SQLite (любая форма, включая ``+pysqlite``)."""
    try:
        parsed = make_url(url)
    except Exception:  # некорректный URL — не in-memory, ошибку поднимет create_engine
        return False
    if parsed.get_backend_name() != "sqlite":
        return False
    return parsed.database is None or parsed.database in ("", ":memory:")


def _ensure_parent_dir(url: str) -> None:
    """Создаёт каталог файловой SQLite-БД (лениво, при создании движка)."""
    parsed = make_url(url)
    if parsed.get_backend_name() != "sqlite" or is_memory_url(url):
        return
    database = parsed.database
    if not database:
        return
    Path(database).expanduser().parent.mkdir(parents=True, exist_ok=True)


def _configure_sqlite(dbapi_connection, _connection_record) -> None:
    """Настройки каждого SQLite-соединения: FK, WAL и ожидание блокировки.

    ``foreign_keys`` нужен для ``ON DELETE CASCADE``; WAL позволяет читать
    историю во время записи расчёта, ``busy_timeout`` ждёт освобождения
    блокировки вместо мгновенной ошибки ``database is locked``.
    """
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=30000")
    finally:
        cursor.close()


def make_engine(url: str | None = None) -> Engine:
    """Движок SQLAlchemy по URL (по умолчанию — из окружения/дефолта).

    Для in-memory SQLite используется ``StaticPool``: все сессии видят одну и ту
    же базу в пределах процесса (иначе каждая сессия получила бы свою пустую БД).
    """
    url = get_database_url() if url is None else url
    kwargs: dict = {}
    if make_url(url).get_backend_name() == "sqlite":
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
        if is_memory_url(url):
            kwargs["poolclass"] = StaticPool
        else:
            _ensure_parent_dir(url)
    engine = create_engine(url, **kwargs)
    # Уникальная метка движка: кэш справочников не должен переезжать между
    # базами при переиспользовании id объекта в тестах/процессе.
    engine._cache_token = uuid4().hex  # type: ignore[attr-defined]
    if engine.dialect.name == "sqlite":
        # Внешние ключи, WAL и таймаут блокировки — на каждом соединении.
        event.listen(engine, "connect", _configure_sqlite)
    return engine


def make_session_factory(engine: Engine | None = None) -> sessionmaker[Session]:
    """Фабрика сессий поверх переданного движка (или движка по умолчанию)."""
    return sessionmaker(
        bind=engine if engine is not None else get_default_engine(),
        expire_on_commit=False,
    )


def get_default_engine() -> Engine:
    """Движок по умолчанию (кэшируется; сбрасывается ``reset_default_engine``)."""
    global _default_engine
    if _default_engine is None:
        _default_engine = make_engine()
    return _default_engine


def get_default_session_factory() -> sessionmaker[Session]:
    """Фабрика сессий по умолчанию поверх закэшированного движка."""
    global _default_session_factory
    if _default_session_factory is None:
        _default_session_factory = make_session_factory(get_default_engine())
    return _default_session_factory


def reset_default_engine() -> None:
    """Сбрасывает кэш движка/фабрики по умолчанию (тесты, смена DATABASE_URL)."""
    global _default_engine, _default_session_factory
    if _default_engine is not None:
        _default_engine.dispose()
    _default_engine = None
    _default_session_factory = None


__all__ = [
    "DATABASE_URL_ENV",
    "DEFAULT_DB_PATH",
    "ROOT",
    "RUNTIME_DIR",
    "get_database_url",
    "get_default_engine",
    "get_default_session_factory",
    "is_memory_url",
    "make_engine",
    "make_session_factory",
    "reset_default_engine",
]

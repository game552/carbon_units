"""Общие фикстуры тестов проекта.

Модуль не выполняет сетевых вызовов и не читает растры при импорте.
"""

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

# Тесты не должны дёргать авто-сидинг справочников при старте приложения:
# это писало бы в БД и зависело от наличия app/data.
os.environ["AUTO_SEED_REFERENCE"] = "0"
# Стабильный секрет сессии в тестах: не создаёт var/session_secret.
os.environ.setdefault("SESSION_SECRET", "pytest-session-secret")
# In-process воркер заданий в тестах выключен: фоновый поток не должен
# конкурировать за БД и мешать детерминированным проверкам.
os.environ["JOB_WORKER_ENABLED"] = "0"
# Тесты не должны запускать retention и трогать локальную var/app.db.
os.environ["HISTORY_RETENTION_DAYS"] = "0"

from app.api.deps import (  # noqa: E402  (env задан до импорта app)
    SESSION_COOKIE_NAME,
    get_session,
    session_token_hash,
)
from app.api.main import app  # noqa: E402
from app.db import repository  # noqa: E402
from app.db.base import Base  # noqa: E402

# Опорный файл данных: если его нет, значит клон «чистый» (данные не в git).
_DATA_ANCHOR = Path(__file__).resolve().parents[1] / "app" / "data" / "areas.geojson"

# Образцы отчёта: в тестах контракта и в моках веба (дрейф-тест).
SAMPLE_PATH = Path(__file__).resolve().parent / "fixtures" / "sample_report.json"
WEB_SAMPLE_PATH = (
    Path(__file__).resolve().parents[1] / "web" / "src" / "mocks" / "sample_report.json"
)

# Маркер для тестов, которым нужны реальные данные из ``app/data``.
# Такие тесты пропускаются на чистом клоне; логика пропуска — в хуке ниже.
requires_data = pytest.mark.skipif(
    not _DATA_ANCHOR.is_file(),
    reason="нет app/data/areas.geojson — данные не входят в git",
)


def pytest_configure(config: pytest.Config) -> None:
    """Регистрирует маркер ``requires_data`` (без предупреждений pytest)."""
    config.addinivalue_line(
        "markers",
        "requires_data: тест требует реальные данные app/data и пропускается без них",
    )
    config.addinivalue_line(
        "markers",
        "requires_network: тест делает реальные сетевые вызовы; по умолчанию пропускается",
    )


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """Пропускает помеченные тесты, если данных в ``app/data`` нет."""
    if _DATA_ANCHOR.is_file():
        return
    skip = pytest.mark.skip(
        reason="нет app/data/areas.geojson — данные не входят в git"
    )
    for item in items:
        if "requires_data" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(scope="session")
def repo_root() -> Path:
    """Корень репозитория — каталог, содержащий `tests/`."""
    return Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def data_dir(repo_root: Path) -> Path:
    """Каталог с данными проекта."""
    return repo_root / "app" / "data"


@pytest.fixture(scope="session")
def baseline_path(data_dir: Path) -> Path:
    """Путь к таблице базовой линии методики."""
    return data_dir / "methodology" / "baseline.csv"


@pytest.fixture(scope="session")
def params_path(data_dir: Path) -> Path:
    """Путь к таблице параметров методики."""
    return data_dir / "methodology" / "parameters.csv"


@pytest.fixture()
def session_factory() -> Iterator[sessionmaker]:
    """Фабрика сессий поверх in-memory SQLite (боевая БД не создаётся).

    Одна и та же фабрика переиспользуется клиентом API и тестами, которые
    наполняют БД напрямую: ``StaticPool`` держит единое соединение, поэтому
    записи видны и через подменённую зависимость сессии.
    """
    engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    try:
        yield sessionmaker(bind=engine, expire_on_commit=False)
    finally:
        engine.dispose()


@pytest.fixture()
def client(session_factory: sessionmaker) -> Iterator[TestClient]:
    """Клиент API с БД в памяти: сессия запроса подменяется фабрикой.

    Если ``app/data`` на месте, справочники заранее импортируются в
    in-memory БД: ``POST /calculate`` читает их из БД (E4), и сквозные
    тесты проверяют тот же путь, что и боевой сервис. На чистом клоне
    справочников нет — расчёт честно вернёт ``failed``.
    """
    if _DATA_ANCHOR.is_file():
        with session_factory() as seed_session:
            repository.ensure_reference_data(session=seed_session)
            seed_session.commit()

    def override_session() -> Iterator[Session]:
        session = session_factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    app.dependency_overrides[get_session] = override_session
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.pop(get_session, None)


def client_session_hash(client: TestClient) -> str:
    """Хэш анонимной сессии текущего тестового клиента."""
    client.get("/calcs")
    token = client.cookies.get(SESSION_COOKIE_NAME)
    assert token
    return session_token_hash(token.split(".")[0])


@pytest.fixture()
def valid_payload() -> dict[str, Any]:
    """Корректное тело запроса на расчёт."""
    return {
        "geometry": {
            "type": "Polygon",
            "coordinates": [
                [[30.0, 56.0], [40.0, 56.0], [40.0, 60.0], [30.0, 60.0], [30.0, 56.0]]
            ],
        },
        "year_start": 2019,
        "year_end": 2029,
        "aoi_ids": ["RU_TVER_01", "RU_VOLOGDA_02"],
    }

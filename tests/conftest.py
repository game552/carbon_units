"""Общие фикстуры тестов проекта.

Модуль не выполняет сетевых вызовов и не читает растры при импорте.
"""

from pathlib import Path

import pytest

# Опорный файл данных: если его нет, значит клон «чистый» (данные не в git).
_DATA_ANCHOR = Path(__file__).resolve().parents[1] / "app" / "data" / "areas.geojson"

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

"""Общие фикстуры тестов проекта.

Модуль не выполняет сетевых вызовов и не читает растры при импорте.
"""

from pathlib import Path

import pytest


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

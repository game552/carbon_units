"""Smoke-тест окружения: ключевые библиотеки импортируются, фикстуры путей согласованы."""

from pathlib import Path

import pytest

# Библиотеки, необходимые проекту; проверяется только импорт.
IMPORTABLE_MODULES = [
    "numpy",
    "pandas",
    "rasterio",
    "pyproj",
    "shapely",
    "fastapi",
    "uvicorn",
    "sqlalchemy",
    "alembic",
    "pytest",
    "httpx",
]


@pytest.mark.parametrize("module_name", IMPORTABLE_MODULES)
def test_module_importable(module_name: str) -> None:
    """Каждая ключевая библиотека импортируется в текущем окружении."""
    __import__(module_name)


def test_path_fixtures(
    repo_root: Path,
    data_dir: Path,
    baseline_path: Path,
    params_path: Path,
) -> None:
    """Фикстуры путей указывают внутрь репозитория и ничего не читают с диска."""
    assert repo_root == Path(__file__).resolve().parents[1]
    assert data_dir == repo_root / "app" / "data"
    assert baseline_path == data_dir / "methodology" / "baseline.csv"
    assert params_path == data_dir / "methodology" / "parameters.csv"

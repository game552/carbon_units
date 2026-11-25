"""Материализация фрагментов растров в локальный каталог (E1).

Модуль не делает сетевых вызовов и не работает с БД: он только раскладывает
полученные байты/файлы по схеме
``{root}/{source_id}/{tile_key}/{role}.tif``, считает SHA-256 и размер и
переиспользует уже готовый файл без перезаписи. Реальная загрузка окна
тайла — задача E2; сюда она передаст содержимое фрагмента.

Каталог по умолчанию — ``var/fragments`` (в Docker это том ``var_data``);
переопределяется переменной окружения ``FRAGMENTS_DIR`` или аргументом
``root``.
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Union

# Переменная окружения с корнем каталога фрагментов.
FRAGMENTS_DIR_ENV = "FRAGMENTS_DIR"

# Корень по умолчанию: app/core/fragments.py -> <repo>/var/fragments.
DEFAULT_FRAGMENTS_ROOT = Path(__file__).resolve().parents[2] / "var" / "fragments"

# Разрешённые идентификаторы: буквы, цифры, ``_``, ``-`` и точка.
_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")

# Размер чанка при потоковом чтении (1 МиБ).
_CHUNK_SIZE = 1024 * 1024

# Тип входных данных: байты или путь к готовому файлу.
DataSource = Union[bytes, bytearray, memoryview, str, os.PathLike[str]]


class FragmentError(RuntimeError):
    """Ошибка материализации фрагмента."""


@dataclass(frozen=True)
class FragmentFile:
    """Готовый локальный фрагмент и его провенанс."""

    path: Path
    sha256: str
    size_bytes: int


def _fragments_root(root: str | os.PathLike[str] | None) -> Path:
    """Корень каталога фрагментов: аргумент, env или значение по умолчанию."""
    if root is not None:
        return Path(root)
    env_value = os.environ.get(FRAGMENTS_DIR_ENV)
    return Path(env_value) if env_value else DEFAULT_FRAGMENTS_ROOT


def _safe_part(value: str, field: str) -> str:
    """Проверяет часть пути (защита от выхода за каталог фрагментов)."""
    if not isinstance(value, str) or not _ID_RE.fullmatch(value) or value in {".", ".."}:
        raise ValueError(
            f"недопустимый {field} {value!r}: разрешены A-Z, a-z, 0-9, '_', '-' и '.'"
        )
    return value


def fragment_path(
    source_id: str,
    tile_key: str,
    role: str,
    root: str | os.PathLike[str] | None = None,
) -> Path:
    """Путь фрагмента ``{root}/{source_id}/{tile_key}/{role}.tif``."""
    base = _fragments_root(root)
    return (
        base
        / _safe_part(source_id, "source_id")
        / _safe_part(tile_key, "tile_key")
        / f"{_safe_part(role, 'role')}.tif"
    )


def _file_sha256(path: Path) -> str:
    """SHA-256 файла потоком (без загрузки целиком в память)."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def describe_fragment(
    source_id: str,
    tile_key: str,
    role: str,
    root: str | os.PathLike[str] | None = None,
) -> FragmentFile | None:
    """Описывает существующий фрагмент (``None``, если файла нет)."""
    path = fragment_path(source_id, tile_key, role, root=root)
    if not path.is_file():
        return None
    return FragmentFile(
        path=path,
        sha256=_file_sha256(path),
        size_bytes=path.stat().st_size,
    )


def _read_content(data: DataSource) -> bytes:
    """Байты фрагмента: из памяти или из локального файла-источника."""
    if isinstance(data, (bytes, bytearray, memoryview)):
        return bytes(data)
    path = Path(data)
    if not path.is_file():
        raise FragmentError(f"нет файла-источника фрагмента: {path}")
    return path.read_bytes()


def materialize_fragment(
    source_id: str,
    tile_key: str,
    role: str,
    data: DataSource,
    *,
    root: str | os.PathLike[str] | None = None,
    overwrite: bool = False,
) -> tuple[FragmentFile, bool]:
    """Кладёт фрагмент на диск и возвращает ``(описание, создан_ли_файл)``.

    Если файл уже существует и ``overwrite=False``, он не перезаписывается:
    возвращается его текущий SHA-256/размер, признак создания ``False``.
    Запись атомарная (временный файл в том же каталоге + ``os.replace``).
    """
    path = fragment_path(source_id, tile_key, role, root=root)
    if path.is_file() and not overwrite:
        existing = describe_fragment(source_id, tile_key, role, root=root)
        if existing is None:  # файл исчез между проверкой и чтением
            raise FragmentError(f"фрагмент исчез при чтении: {path}")
        return existing, False

    content = _read_content(data)
    path.parent.mkdir(parents=True, exist_ok=True)

    descriptor, temp_name = tempfile.mkstemp(
        prefix=f"{path.name}.", suffix=".tmp", dir=path.parent
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
        os.replace(temp_path, path)
    finally:
        if temp_path.exists():
            temp_path.unlink()

    result = describe_fragment(source_id, tile_key, role, root=root)
    if result is None:
        raise FragmentError(f"фрагмент не найден после записи: {path}")
    return result, True


__all__ = [
    "DEFAULT_FRAGMENTS_ROOT",
    "FRAGMENTS_DIR_ENV",
    "FragmentError",
    "FragmentFile",
    "describe_fragment",
    "fragment_path",
    "materialize_fragment",
]

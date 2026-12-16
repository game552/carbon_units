"""Каталог файлов данных и проверка провенанса по SHA-256 (срез S6).

Модуль читает ``app/data/file_catalog.csv`` и сверяет фактические файлы
с записями каталога: наличие, размер и SHA-256. Никаких сетевых вызовов и
side effect'ов на импорте нет — всё выполняется по явному вызову функций.
"""

from __future__ import annotations

import csv
import hashlib
import math
import threading
from collections import OrderedDict
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Iterable

# Имя файла каталога внутри каталога данных.
CATALOG_FILENAME = "file_catalog.csv"
# Колонки, без которых проверка провенанса невозможна.
REQUIRED_COLUMNS = ("relative_path", "aoi_id", "size_bytes", "sha256")
# Размер чанка при потоковом чтении файла (1 МиБ).
DEFAULT_CHUNK_SIZE = 1024 * 1024
# Каталог данных по умолчанию: app/core/catalog.py -> app/data.
DEFAULT_DATA_DIR = Path(__file__).resolve().parents[1] / "data"


class CheckStatus(str, Enum):
    """Статус проверки одной записи каталога."""

    OK = "ok"
    MISSING = "missing"
    SIZE_MISMATCH = "size_mismatch"
    SHA_MISMATCH = "sha_mismatch"
    INVALID_PATH = "invalid_path"


@dataclass(frozen=True)
class FileCheck:
    """Результат проверки провенанса одного файла."""

    relative_path: str
    aoi_id: str | None
    status: CheckStatus
    expected_size: int
    actual_size: int | None
    expected_sha256: str
    actual_sha256: str | None

    @property
    def ok(self) -> bool:
        """Файл прошёл проверку."""
        return self.status is CheckStatus.OK


@dataclass(frozen=True)
class CatalogReport:
    """Агрегированный результат проверки каталога (одного AOI или всех записей)."""

    aoi_id: str | None
    checks: tuple[FileCheck, ...]

    @property
    def total(self) -> int:
        """Сколько записей проверено."""
        return len(self.checks)

    @property
    def ok_count(self) -> int:
        """Сколько записей прошло проверку."""
        return sum(1 for check in self.checks if check.ok)

    @property
    def failed_count(self) -> int:
        """Сколько записей не прошло проверку."""
        return self.total - self.ok_count

    @property
    def ok(self) -> bool:
        """Все проверенные записи в порядке (пустой набор считается успешным)."""
        return self.failed_count == 0

    @property
    def by_status(self) -> dict[str, int]:
        """Количество записей по каждому статусу."""
        counts = {status.value: 0 for status in CheckStatus}
        for check in self.checks:
            counts[check.status.value] += 1
        # Нулевые статусы не нужны потребителю агрегата.
        return {status: count for status, count in counts.items() if count}


def _resolve_data_dir(data_dir: str | Path | None) -> Path:
    """Приводит каталог данных к ``Path`` (по умолчанию ``app/data``)."""
    return Path(data_dir) if data_dir is not None else DEFAULT_DATA_DIR


def _is_missing(value: Any) -> bool:
    """Пустое значение ячейки CSV/БД: None, NaN или пустая строка."""
    if value is None:
        return True
    if isinstance(value, float) and math.isnan(value):
        return True
    return isinstance(value, str) and not value.strip()


def load_catalog(catalog_path: str | Path | None = None) -> list[dict[str, str]]:
    """Загружает каталог файлов из CSV (``utf-8-sig``) и проверяет колонки."""
    path = (
        Path(catalog_path)
        if catalog_path is not None
        else DEFAULT_DATA_DIR / CATALOG_FILENAME
    )
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        columns = set(reader.fieldnames or [])
        missing = [column for column in REQUIRED_COLUMNS if column not in columns]
        if missing:
            raise ValueError(f"в каталоге {path} нет обязательных колонок: {missing}")
        return [dict(row) for row in reader]


def catalog_index(catalog: Any) -> dict[str, dict[str, Any]]:
    """Каталог в виде ``{relative_path: запись}`` для быстрого поиска.

    Принимает список словарей (CSV- и БД-режим). Записи без
    ``relative_path`` (``None``/``NaN``/пустая строка) пропускаются: по ним
    нечего искать. Прочие типы отвергаются ``TypeError``.
    """
    if catalog is None:
        return {}
    if isinstance(catalog, (list, tuple)):
        records = list(catalog)
    else:
        raise TypeError(
            "catalog_index ожидает список словарей, "
            f"получено {type(catalog)!r}"
        )

    index: dict[str, dict[str, Any]] = {}
    for row in records:
        if not isinstance(row, dict):
            continue
        relative_path = row.get("relative_path")
        if _is_missing(relative_path):
            continue
        key = str(relative_path).strip()
        if not key:
            continue
        index[key] = row
    return index


def select_aoi(catalog: list[dict[str, Any]], aoi_id: str) -> list[dict[str, Any]]:
    """Оставляет в каталоге записи выбранного AOI.

    Бросает ``ValueError``, если такого AOI в каталоге нет.
    """
    selected = [
        row for row in catalog if not _is_missing(row.get("aoi_id")) and str(row.get("aoi_id")) == aoi_id
    ]
    if not selected:
        raise ValueError(f"AOI {aoi_id!r} отсутствует в каталоге файлов")
    return selected


# Кэш (путь, размер, mtime_ns) -> (sha256, размер). Файлы материализации
# неизменяемы после записи, поэтому повторный провенанс не перечитывает их.
_SHA_CACHE_MAX = 256
_SHA_CACHE: OrderedDict[tuple[str, int, int], tuple[str, int]] = OrderedDict()
_SHA_CACHE_LOCK = threading.Lock()


def sha256_file_with_size(path: str | Path) -> tuple[str, int]:
    """Потоковые SHA-256 и размер файла с кэшем по (путь, размер, mtime_ns)."""
    file_path = Path(path)
    stat = file_path.stat()
    key = (str(file_path.resolve()), stat.st_size, stat.st_mtime_ns)
    with _SHA_CACHE_LOCK:
        cached = _SHA_CACHE.get(key)
        if cached is not None:
            _SHA_CACHE.move_to_end(key)
            return cached
    digest = hashlib.sha256()
    with file_path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(DEFAULT_CHUNK_SIZE), b""):
            digest.update(chunk)
    result = (digest.hexdigest(), int(stat.st_size))
    with _SHA_CACHE_LOCK:
        _SHA_CACHE[key] = result
        _SHA_CACHE.move_to_end(key)
        while len(_SHA_CACHE) > _SHA_CACHE_MAX:
            _SHA_CACHE.popitem(last=False)
    return result


def sha256_file(path: str | Path, chunk_size: int = DEFAULT_CHUNK_SIZE) -> str:
    """Считает SHA-256 файла потоково, не загружая его целиком в память."""
    if chunk_size <= 0:
        raise ValueError("chunk_size должен быть положительным")
    if chunk_size == DEFAULT_CHUNK_SIZE:
        return sha256_file_with_size(path)[0]
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_file(
    relative_path: str,
    *,
    expected_size: int,
    expected_sha256: str,
    data_dir: str | Path | None = None,
    aoi_id: str | None = None,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> FileCheck:
    """Проверяет один файл по наличию, размеру и SHA-256."""
    expected_size = int(expected_size)
    expected_sha256 = str(expected_sha256)
    base = _resolve_data_dir(data_dir)
    # Путь обязан оставаться внутри каталога данных: защита от обхода каталога.
    path = (base / relative_path).resolve()

    if not path.is_relative_to(base.resolve()):
        return FileCheck(
            relative_path=relative_path,
            aoi_id=aoi_id,
            status=CheckStatus.INVALID_PATH,
            expected_size=expected_size,
            actual_size=None,
            expected_sha256=expected_sha256,
            actual_sha256=None,
        )

    if not path.is_file():
        return FileCheck(
            relative_path=relative_path,
            aoi_id=aoi_id,
            status=CheckStatus.MISSING,
            expected_size=expected_size,
            actual_size=None,
            expected_sha256=expected_sha256,
            actual_sha256=None,
        )

    actual_size = path.stat().st_size
    if actual_size != expected_size:
        return FileCheck(
            relative_path=relative_path,
            aoi_id=aoi_id,
            status=CheckStatus.SIZE_MISMATCH,
            expected_size=expected_size,
            actual_size=actual_size,
            expected_sha256=expected_sha256,
            actual_sha256=None,
        )

    actual_sha256 = sha256_file(path, chunk_size=chunk_size)
    status = (
        CheckStatus.OK
        if actual_sha256 == expected_sha256.lower()
        else CheckStatus.SHA_MISMATCH
    )
    return FileCheck(
        relative_path=relative_path,
        aoi_id=aoi_id,
        status=status,
        expected_size=expected_size,
        actual_size=actual_size,
        expected_sha256=expected_sha256,
        actual_sha256=actual_sha256,
    )


def _iter_record_checks(
    records: Iterable[dict[str, object]],
    data_dir: Path,
    chunk_size: int,
) -> tuple[FileCheck, ...]:
    """Проверяет последовательность записей каталога."""
    checks = []
    for record in records:
        aoi_raw = record.get("aoi_id")
        check = verify_file(
            str(record["relative_path"]),
            expected_size=record["size_bytes"],
            expected_sha256=str(record["sha256"]),
            data_dir=data_dir,
            aoi_id=None if _is_missing(aoi_raw) else str(aoi_raw),
            chunk_size=chunk_size,
        )
        checks.append(check)
    return tuple(checks)


def verify_catalog(
    aoi_id: str | None = None,
    *,
    catalog: list[dict[str, Any]] | None = None,
    catalog_path: str | Path | None = None,
    data_dir: str | Path | None = None,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> CatalogReport:
    """Проверяет провенанс записей выбранного AOI (или всех записей каталога).

    ``catalog`` позволяет переиспользовать уже загруженную таблицу; иначе
    каталог читается из ``catalog_path`` (по умолчанию ``app/data/file_catalog.csv``).
    Файлы ищутся от корня ``data_dir`` по полю ``relative_path``.
    """
    table = catalog if catalog is not None else load_catalog(catalog_path)
    selected = table if aoi_id is None else select_aoi(table, aoi_id)
    base = _resolve_data_dir(data_dir)

    checks = _iter_record_checks(selected, base, chunk_size)
    return CatalogReport(aoi_id=aoi_id, checks=checks)

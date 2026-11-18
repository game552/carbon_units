"""Файловый кэш источников данных: cache-first слой (срез S11).

Кэш полностью локальный, без БД и веба. Лейаут::

    {cache_root}/{source_id}/{aoi_id}/{version}/manifest.json

``manifest.json`` описывает содержимое версии: идентификаторы, время
создания, версию схемы и список файлов с размером, SHA-256 и датой.

Сеть используется только через явно переданный/зарегистрированный
``SourceFetcher`` и только при промахе кэша. Если данные в кэше есть и
проходят сверку size/sha256, :func:`ensure_cached` ничего не загружает —
это и есть офлайн-режим.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Mapping

from app.core.catalog import CheckStatus, FileCheck, sha256_file, verify_file
from app.core.fetch import SourceFetcher, resolve_fetcher

# Имя файла манифеста внутри каталога версии.
MANIFEST_FILENAME = "manifest.json"
# Версия схемы манифеста: менять при несовместимом изменении полей.
MANIFEST_SCHEMA_VERSION = 1
# Каталог кэша по умолчанию: app/core/cache.py -> app/data/cache.
DEFAULT_CACHE_DIR = Path(__file__).resolve().parents[1] / "data" / "cache"
# Обязательные поля манифеста и записи о файле.
MANIFEST_REQUIRED_KEYS = (
    "schema_version",
    "source_id",
    "aoi_id",
    "version",
    "created_at",
    "files",
)
FILE_ENTRY_REQUIRED_KEYS = ("relative_path", "size_bytes", "sha256", "date")


class CacheError(RuntimeError):
    """Базовая ошибка слоя кэша."""


class ManifestError(CacheError, ValueError):
    """Манифест отсутствует в ожидаемом виде или не соответствует запросу."""


@dataclass(frozen=True)
class CacheReport:
    """Результат сверки версии кэша с её манифестом."""

    source_id: str
    aoi_id: str
    version: str
    path: Path
    manifest: Mapping[str, object] | None
    checks: tuple[FileCheck, ...]

    @property
    def total(self) -> int:
        """Сколько файлов перечислено в манифесте."""
        return len(self.checks)

    @property
    def ok_count(self) -> int:
        """Сколько файлов прошло сверку."""
        return sum(1 for check in self.checks if check.ok)

    @property
    def failed_count(self) -> int:
        """Сколько файлов не прошло сверку."""
        return self.total - self.ok_count

    @property
    def ok(self) -> bool:
        """Манифест есть и все перечисленные файлы совпали."""
        return self.manifest is not None and self.failed_count == 0

    @property
    def by_status(self) -> dict[str, int]:
        """Количество файлов по каждому ненулевому статусу."""
        counts = {status.value: 0 for status in CheckStatus}
        for check in self.checks:
            counts[check.status.value] += 1
        return {status: count for status, count in counts.items() if count}


def _segment(value: str, name: str) -> str:
    """Проверяет, что значение годится как один сегмент пути (без обхода)."""
    text = str(value)
    if (
        not text
        or text in {".", ".."}
        or any(separator in text for separator in ("/", "\\"))
        or Path(text).drive
    ):
        raise ValueError(f"недопустимое значение {name}: {value!r}")
    return text


def _cache_root(cache_root: str | Path | None) -> Path:
    """Приводит корень кэша к ``Path`` (по умолчанию ``app/data/cache``)."""
    return Path(cache_root) if cache_root is not None else DEFAULT_CACHE_DIR


def cache_dir(
    source_id: str,
    aoi_id: str,
    version: str,
    *,
    cache_root: str | Path | None = None,
) -> Path:
    """Каталог версии источника: ``{root}/{source_id}/{aoi_id}/{version}``."""
    root = _cache_root(cache_root)
    return (
        root
        / _segment(source_id, "source_id")
        / _segment(aoi_id, "aoi_id")
        / _segment(version, "version")
    )


def manifest_path(
    source_id: str,
    aoi_id: str,
    version: str,
    *,
    cache_root: str | Path | None = None,
) -> Path:
    """Путь к ``manifest.json`` версии источника."""
    return cache_dir(source_id, aoi_id, version, cache_root=cache_root) / MANIFEST_FILENAME


def validate_manifest(
    manifest: object,
    *,
    source_id: str | None = None,
    aoi_id: str | None = None,
    version: str | None = None,
    path: str | Path | None = None,
) -> dict:
    """Проверяет структуру манифеста и (опционально) его идентификаторы.

    Бросает :class:`ManifestError` с понятным сообщением.
    """
    where = f"манифест {path}" if path is not None else "манифест"
    if not isinstance(manifest, Mapping):
        raise ManifestError(f"{where}: ожидался JSON-объект")

    missing = [key for key in MANIFEST_REQUIRED_KEYS if key not in manifest]
    if missing:
        raise ManifestError(f"{where}: нет обязательных полей: {missing}")

    schema = manifest["schema_version"]
    if isinstance(schema, bool) or not isinstance(schema, int):
        raise ManifestError(f"{where}: schema_version должна быть числом, получено {schema!r}")
    if schema != MANIFEST_SCHEMA_VERSION:
        raise ManifestError(
            f"{where}: неподдерживаемая версия схемы {schema} (ожидается {MANIFEST_SCHEMA_VERSION})"
        )

    for key, expected in (
        ("source_id", source_id),
        ("aoi_id", aoi_id),
        ("version", version),
    ):
        if expected is not None and str(manifest[key]) != str(expected):
            raise ManifestError(
                f"{where}: {key}={manifest[key]!r} не совпадает с ожидаемым {expected!r}"
            )

    entries = manifest["files"]
    if not isinstance(entries, list):
        raise ManifestError(f"{where}: files должен быть списком, получено {type(entries).__name__}")
    if not entries:
        raise ManifestError(f"{where}: files не может быть пустым")
    for index, entry in enumerate(entries):
        if not isinstance(entry, Mapping):
            raise ManifestError(f"{where}: files[{index}] должен быть объектом")
        absent = [key for key in FILE_ENTRY_REQUIRED_KEYS if key not in entry]
        if absent:
            raise ManifestError(f"{where}: files[{index}] без полей: {absent}")

        relative_path = entry["relative_path"]
        if not isinstance(relative_path, str):
            raise ManifestError(
                f"{where}: files[{index}].relative_path должен быть строкой, "
                f"получено {relative_path!r}"
            )

        size_bytes = entry["size_bytes"]
        # bool — подкласс int, но размером файла быть не может.
        if isinstance(size_bytes, bool) or not isinstance(size_bytes, int):
            raise ManifestError(
                f"{where}: files[{index}].size_bytes должен быть целым числом, "
                f"получено {size_bytes!r}"
            )
        if size_bytes < 0:
            raise ManifestError(
                f"{where}: files[{index}].size_bytes не может быть отрицательным: "
                f"{size_bytes!r}"
            )

        sha256 = entry["sha256"]
        if (
            not isinstance(sha256, str)
            or len(sha256) != 64
            or any(char not in "0123456789abcdefABCDEF" for char in sha256)
        ):
            raise ManifestError(
                f"{where}: files[{index}].sha256 должен быть строкой из 64 hex-символов, "
                f"получено {sha256!r}"
            )

        file_date = entry["date"]
        if not isinstance(file_date, str):
            raise ManifestError(
                f"{where}: files[{index}].date должен быть строкой, "
                f"получено {file_date!r}"
            )

    return dict(manifest)


def read_manifest(
    source_id: str,
    aoi_id: str,
    version: str,
    *,
    cache_root: str | Path | None = None,
) -> dict | None:
    """Читает и валидирует манифест версии; ``None`` — манифеста нет."""
    path = manifest_path(source_id, aoi_id, version, cache_root=cache_root)
    try:
        if not path.is_file():
            return None
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ManifestError(f"манифест {path} не читается как UTF-8: {exc}") from exc
    except OSError as exc:
        raise ManifestError(f"манифест {path} не читается: {exc}") from exc
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ManifestError(f"манифест {path} повреждён: {exc}") from exc
    except (TypeError, ValueError) as exc:
        raise ManifestError(f"манифест {path} повреждён: {exc}") from exc
    return validate_manifest(
        payload, source_id=source_id, aoi_id=aoi_id, version=version, path=path
    )


def _file_entry(path: Path, base: Path) -> dict[str, object]:
    """Строит запись манифеста для одного файла внутри каталога версии."""
    stat = path.stat()
    relative = path.resolve().relative_to(base.resolve()).as_posix()
    file_date = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).date().isoformat()
    return {
        "relative_path": relative,
        "size_bytes": stat.st_size,
        "sha256": sha256_file(path),
        "date": file_date,
    }


def _atomic_write_json(path: Path, payload: Mapping[str, object]) -> None:
    """Пишет JSON атомарно: временный файл в том же каталоге + ``os.replace``.

    При любой ошибке временный файл удаляется, частичного манифеста не остаётся.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    descriptor, temp_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    temp = Path(temp_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def write_manifest(
    source_id: str,
    aoi_id: str,
    version: str,
    files: Iterable[str | Path],
    *,
    cache_root: str | Path | None = None,
    created_at: datetime | None = None,
) -> Path:
    """Записывает манифест версии по фактическим файлам и возвращает его путь.

    ``files`` — пути файлов внутри каталога версии (абсолютные или
    относительные от него). Размер и SHA-256 считаются здесь же; ``date`` —
    дата изменения файла в UTC. Пустой список файлов отвергается.
    """
    target_dir = cache_dir(source_id, aoi_id, version, cache_root=cache_root)
    target_dir.mkdir(parents=True, exist_ok=True)

    root = target_dir.resolve()
    entries: list[dict[str, object]] = []
    for item in files:
        path = Path(item)
        if not path.is_absolute():
            path = target_dir / path
        if not path.is_file():
            raise FileNotFoundError(f"файл кэша не найден: {path}")
        if not path.resolve().is_relative_to(root):
            raise ValueError(f"файл {path} находится вне каталога версии {target_dir}")
        entries.append(_file_entry(path, target_dir))

    if not entries:
        raise ValueError("нельзя записать манифест без файлов")

    created = created_at or datetime.now(timezone.utc)
    manifest = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "source_id": _segment(source_id, "source_id"),
        "aoi_id": _segment(aoi_id, "aoi_id"),
        "version": _segment(version, "version"),
        "created_at": created.astimezone(timezone.utc).isoformat(timespec="seconds"),
        "files": entries,
    }
    path = target_dir / MANIFEST_FILENAME
    _atomic_write_json(path, manifest)
    return path


def verify_cache(
    source_id: str,
    aoi_id: str,
    version: str,
    *,
    cache_root: str | Path | None = None,
) -> CacheReport:
    """Сверяет файлы версии кэша с манифестом (size + SHA-256).

    Статусы файлов: ``ok``, ``missing``, ``size_mismatch``, ``sha_mismatch``.
    Если манифеста нет, отчёт пуст и невалиден (``ok is False``).
    """
    path = cache_dir(source_id, aoi_id, version, cache_root=cache_root)
    manifest = read_manifest(source_id, aoi_id, version, cache_root=cache_root)
    checks: tuple[FileCheck, ...] = ()
    if manifest is not None:
        checks = tuple(
            verify_file(
                str(entry["relative_path"]),
                expected_size=entry["size_bytes"],
                expected_sha256=str(entry["sha256"]),
                data_dir=path,
                aoi_id=aoi_id,
            )
            for entry in manifest["files"]
        )
    return CacheReport(
        source_id=source_id,
        aoi_id=aoi_id,
        version=version,
        path=path,
        manifest=manifest,
        checks=checks,
    )


def is_cached(
    source_id: str,
    aoi_id: str,
    version: str,
    *,
    cache_root: str | Path | None = None,
) -> bool:
    """Кэш валиден: манифест есть и все файлы совпали по размеру и SHA-256.

    Повреждённый/чужой манифест считается промахом кэша (``False``).
    """
    try:
        return verify_cache(source_id, aoi_id, version, cache_root=cache_root).ok
    except (ManifestError, CacheError, OSError, TypeError, ValueError):
        # Любая порча манифеста/файлов — это промах кэша, а не исключение.
        return False


def ensure_cached(
    source_id: str,
    aoi_id: str,
    version: str,
    *,
    fetcher: SourceFetcher | None = None,
    cache_root: str | Path | None = None,
) -> Path:
    """Возвращает каталог валидной версии кэша, иначе загружает её.

    Cache-first: при валидном кэше ``fetcher`` не вызывается вовсе (офлайн).
    При промахе используется переданный ``fetcher``, затем из реестра
    ``app.core.fetch``, иначе :class:`FetchNotConfigured`. После загрузки
    манифест пишется атомарно.
    """
    if is_cached(source_id, aoi_id, version, cache_root=cache_root):
        return cache_dir(source_id, aoi_id, version, cache_root=cache_root)

    target_dir = cache_dir(source_id, aoi_id, version, cache_root=cache_root)
    source = resolve_fetcher(source_id, fetcher)
    target_dir.mkdir(parents=True, exist_ok=True)

    produced = source.fetch(source_id, aoi_id, version, target_dir)
    paths = [Path(item) for item in produced]
    if not paths:
        raise CacheError(
            f"источник {source_id!r} не вернул файлов для AOI {aoi_id!r}, версия {version!r}"
        )

    root = target_dir.resolve()
    for path in paths:
        if not path.is_absolute():
            path = target_dir / path
        if not path.is_file():
            raise CacheError(f"источник {source_id!r} указал несуществующий файл: {path}")
        if not path.resolve().is_relative_to(root):
            raise CacheError(f"файл {path} находится вне каталога кэша {target_dir}")

    write_manifest(source_id, aoi_id, version, paths, cache_root=cache_root)
    return target_dir

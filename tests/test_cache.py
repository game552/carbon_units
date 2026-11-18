"""Тесты файлового кэша источников (срез S11).

Сеть не используется: все сценарии работают во временном каталоге
``tmp_path``, источник подменяется локальным ``StubFetcher``. ``app/data``
не изменяется — корень кэша всегда указывается явно.
"""

from __future__ import annotations

import json
import socket
from datetime import date
from pathlib import Path

import pytest

from app.core import cache as cache_module
from app.core.cache import (
    MANIFEST_FILENAME,
    MANIFEST_SCHEMA_VERSION,
    ManifestError,
    cache_dir,
    ensure_cached,
    is_cached,
    manifest_path,
    read_manifest,
    verify_cache,
    write_manifest,
)
from app.core.catalog import CheckStatus, sha256_file
from app.core.fetch import (
    FetchNotConfigured,
    NotConfiguredFetcher,
    StubFetcher,
    get_fetcher,
    register_fetcher,
    unregister_fetcher,
)


@pytest.fixture
def cache_root(tmp_path: Path) -> Path:
    """Изолированный корень кэша."""
    return tmp_path / "cache"


@pytest.fixture
def source_dir(tmp_path: Path) -> Path:
    """Локальный «источник» с вложенным файлом."""
    root = tmp_path / "source"
    (root / "nested").mkdir(parents=True)
    (root / "a.txt").write_text("alpha\n", encoding="utf-8")
    (root / "nested" / "b.bin").write_bytes(b"\x00\x01\x02")
    return root


def _corrupt_same_size(path: Path) -> None:
    """Портит файл, не меняя его размер (чтобы сработала проверка SHA-256)."""
    data = bytearray(path.read_bytes())
    data[0] ^= 0xFF
    path.write_bytes(bytes(data))


def test_first_call_writes_manifest_second_call_uses_cache(
    cache_root: Path, source_dir: Path
) -> None:
    """Первый вызов пишет манифест, второй берёт данные из кэша без fetcher'а."""
    fetcher = StubFetcher(source_dir)

    first = ensure_cached("gfc", "AOI_1", "2025", fetcher=fetcher, cache_root=cache_root)
    assert first == cache_dir("gfc", "AOI_1", "2025", cache_root=cache_root)
    assert fetcher.call_count == 1
    assert is_cached("gfc", "AOI_1", "2025", cache_root=cache_root)

    manifest = read_manifest("gfc", "AOI_1", "2025", cache_root=cache_root)
    assert manifest is not None
    assert manifest["schema_version"] == MANIFEST_SCHEMA_VERSION
    assert manifest["source_id"] == "gfc"
    assert manifest["aoi_id"] == "AOI_1"
    assert manifest["version"] == "2025"
    assert "created_at" in manifest

    entries = {entry["relative_path"]: entry for entry in manifest["files"]}
    assert set(entries) == {"a.txt", "nested/b.bin"}
    for relative_path, entry in entries.items():
        path = first / relative_path
        assert entry["size_bytes"] == path.stat().st_size
        assert entry["sha256"] == sha256_file(path)
        assert len(entry["sha256"]) == 64
        # Дата — валидный ISO-формат (YYYY-MM-DD).
        assert date.fromisoformat(entry["date"])

    second = ensure_cached("gfc", "AOI_1", "2025", fetcher=fetcher, cache_root=cache_root)
    assert second == first
    # Ключевая проверка cache-first: fetcher больше не вызывался.
    assert fetcher.call_count == 1


def test_corrupted_file_gives_sha_mismatch_and_refetch(
    cache_root: Path, source_dir: Path
) -> None:
    """Порча файла даёт ``sha_mismatch``, кэш невалиден и перезагружается."""
    fetcher = StubFetcher(source_dir)
    version_dir = ensure_cached("gfc", "AOI_2", "2025", fetcher=fetcher, cache_root=cache_root)

    _corrupt_same_size(version_dir / "a.txt")
    report = verify_cache("gfc", "AOI_2", "2025", cache_root=cache_root)

    assert report.ok is False
    assert report.by_status == {"ok": 1, "sha_mismatch": 1}
    broken = [check for check in report.checks if check.relative_path == "a.txt"]
    assert [check.status for check in broken] == [CheckStatus.SHA_MISMATCH]
    assert is_cached("gfc", "AOI_2", "2025", cache_root=cache_root) is False

    ensure_cached("gfc", "AOI_2", "2025", fetcher=fetcher, cache_root=cache_root)
    assert fetcher.call_count == 2
    assert is_cached("gfc", "AOI_2", "2025", cache_root=cache_root)


def test_verify_cache_reports_missing_and_size_mismatch(
    cache_root: Path, source_dir: Path
) -> None:
    """Отсутствие файла и другой размер дают статусы ``missing``/``size_mismatch``."""
    fetcher = StubFetcher(source_dir)
    version_dir = ensure_cached("gfc", "AOI_3", "2025", fetcher=fetcher, cache_root=cache_root)

    (version_dir / "nested" / "b.bin").unlink()
    with open(version_dir / "a.txt", "ab") as handle:
        handle.write(b"extra")

    report = verify_cache("gfc", "AOI_3", "2025", cache_root=cache_root)
    assert report.ok is False
    assert report.by_status == {"size_mismatch": 1, "missing": 1}


def test_not_configured_fetcher_raises_without_network(
    cache_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Незаданный источник падает понятной ошибкой, не пытаясь в сеть."""

    def _no_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("сетевой вызов запрещён в тестах кэша")

    monkeypatch.setattr(socket, "socket", _no_network)
    monkeypatch.setattr(socket, "create_connection", _no_network)

    with pytest.raises(FetchNotConfigured) as excinfo:
        ensure_cached(
            "gfc", "AOI_4", "2025", fetcher=NotConfiguredFetcher(), cache_root=cache_root
        )

    message = str(excinfo.value)
    assert "gfc" in message
    assert "не реализована" in message

    report = verify_cache("gfc", "AOI_4", "2025", cache_root=cache_root)
    assert report.manifest is None
    assert report.ok is False
    # Каталог версии мог быть создан, но файлов и манифеста в нём нет.
    assert list(cache_dir("gfc", "AOI_4", "2025", cache_root=cache_root).iterdir()) == []


def test_ensure_cached_without_fetcher_uses_not_configured(
    cache_root: Path,
) -> None:
    """Без fetcher'а и регистрации используется заглушка-ошибка."""
    assert get_fetcher("gfc-unregistered") is None
    with pytest.raises(FetchNotConfigured, match="не реализована"):
        ensure_cached("gfc-unregistered", "AOI_1", "2025", cache_root=cache_root)


def test_manifest_write_is_atomic(
    cache_root: Path, source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Сбой ``os.replace`` не оставляет ни манифеста, ни временных файлов."""
    version_dir = cache_dir("gfc", "AOI_5", "2025", cache_root=cache_root)
    version_dir.mkdir(parents=True)
    (version_dir / "a.txt").write_text("alpha\n", encoding="utf-8")

    def _broken_replace(src: object, dst: object) -> None:
        raise OSError("replace упал")

    monkeypatch.setattr(cache_module.os, "replace", _broken_replace)
    with pytest.raises(OSError, match="replace упал"):
        write_manifest("gfc", "AOI_5", "2025", ["a.txt"], cache_root=cache_root)

    assert not manifest_path("gfc", "AOI_5", "2025", cache_root=cache_root).exists()
    leftovers = sorted(path.name for path in version_dir.iterdir())
    assert leftovers == ["a.txt"]

    # После восстановления запись проходит полностью.
    monkeypatch.undo()
    write_manifest("gfc", "AOI_5", "2025", ["a.txt"], cache_root=cache_root)
    manifest = read_manifest("gfc", "AOI_5", "2025", cache_root=cache_root)
    assert manifest is not None
    assert [entry["relative_path"] for entry in manifest["files"]] == ["a.txt"]
    payload = json.loads(
        manifest_path("gfc", "AOI_5", "2025", cache_root=cache_root).read_text(encoding="utf-8")
    )
    assert payload["schema_version"] == MANIFEST_SCHEMA_VERSION


def test_layout_isolates_source_aoi_and_version(
    cache_root: Path, source_dir: Path
) -> None:
    """Разные source/aoi/version живут в разных каталогах и не мешают друг другу."""
    fetcher = StubFetcher(source_dir)
    combinations = [
        ("gfc", "AOI_1", "2025"),
        ("gfc", "AOI_1", "2026"),
        ("gfc", "AOI_2", "2025"),
        ("sentinel2", "AOI_1", "2025"),
    ]
    dirs = {
        key: ensure_cached(*key, fetcher=fetcher, cache_root=cache_root) for key in combinations
    }

    assert len(set(dirs.values())) == len(combinations)
    for key, version_dir in dirs.items():
        assert version_dir.is_dir()
        assert (version_dir / MANIFEST_FILENAME).is_file()
        manifest = read_manifest(*key, cache_root=cache_root)
        assert manifest is not None
        assert (manifest["source_id"], manifest["aoi_id"], manifest["version"]) == key
        assert is_cached(*key, cache_root=cache_root)
    # Кэш-промах случился ровно по одному разу на каждый набор.
    assert fetcher.call_count == len(combinations)


@pytest.mark.parametrize(
    ("source_id", "aoi_id", "version"),
    [
        ("..", "AOI_1", "2025"),
        ("gfc", "AOI/1", "2025"),
        ("gfc", "AOI_1", ""),
        ("gfc", "AOI_1", r"2025\.."),
    ],
)
def test_cache_dir_rejects_path_escapes(
    source_id: str, aoi_id: str, version: str, cache_root: Path
) -> None:
    """Сегменты пути валидируются: обход каталога кэша невозможен."""
    with pytest.raises(ValueError):
        cache_dir(source_id, aoi_id, version, cache_root=cache_root)


def _manifest_payload(*, size_bytes: object = 6) -> dict[str, object]:
    """Валидный по форме манифест; поля можно подменить для негативных тестов."""
    return {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "source_id": "gfc",
        "aoi_id": "AOI_X",
        "version": "2025",
        "created_at": "2025-01-01T00:00:00+00:00",
        "files": [
            {
                "relative_path": "a.txt",
                "size_bytes": size_bytes,
                "sha256": "0" * 64,
                "date": "2025-01-01",
            }
        ],
    }


def _write_manifest_payload(cache_root: Path, payload: object) -> Path:
    """Пишет манифест напрямую, имитируя порчу файла на диске."""
    path = manifest_path("gfc", "AOI_X", "2025", cache_root=cache_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_manifest_not_utf8_is_manifest_error(cache_root: Path) -> None:
    """Битые байты манифеста — ManifestError, для кэша это промах."""
    path = manifest_path("gfc", "AOI_X", "2025", cache_root=cache_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'{"schema_version": 1, "\xff\xfe": 1}')

    with pytest.raises(ManifestError, match="UTF-8"):
        read_manifest("gfc", "AOI_X", "2025", cache_root=cache_root)
    assert is_cached("gfc", "AOI_X", "2025", cache_root=cache_root) is False


@pytest.mark.parametrize("size_bytes", [None, "6", -1, 1.5, True])
def test_manifest_invalid_size_bytes_is_rejected(
    cache_root: Path, size_bytes: object
) -> None:
    """size_bytes обязан быть целым неотрицательным числом, иначе — ошибка."""
    _write_manifest_payload(cache_root, _manifest_payload(size_bytes=size_bytes))

    with pytest.raises(ManifestError, match="size_bytes"):
        read_manifest("gfc", "AOI_X", "2025", cache_root=cache_root)
    assert is_cached("gfc", "AOI_X", "2025", cache_root=cache_root) is False


def test_manifest_empty_files_is_invalid(cache_root: Path) -> None:
    """Пустой список files не описывает содержимое версии — кэш невалиден."""
    payload = _manifest_payload()
    payload["files"] = []
    _write_manifest_payload(cache_root, payload)

    with pytest.raises(ManifestError, match="пустым"):
        read_manifest("gfc", "AOI_X", "2025", cache_root=cache_root)
    assert is_cached("gfc", "AOI_X", "2025", cache_root=cache_root) is False


def test_new_aoi_and_version_via_registry(
    cache_root: Path, tmp_path: Path
) -> None:
    """Новый контур/период подключается регистрацией fetcher'а, без правок кода."""
    new_source = tmp_path / "sentinel_source"
    new_source.mkdir()
    (new_source / "scene.tif").write_bytes(b"scene")
    fetcher = StubFetcher(new_source)

    register_fetcher("sentinel2", fetcher)
    try:
        assert get_fetcher("sentinel2") is fetcher
        version_dir = ensure_cached("sentinel2", "AOI_NEW", "2026", cache_root=cache_root)
        assert version_dir == cache_dir(
            "sentinel2", "AOI_NEW", "2026", cache_root=cache_root
        )
        assert is_cached("sentinel2", "AOI_NEW", "2026", cache_root=cache_root)
        assert fetcher.calls == [("sentinel2", "AOI_NEW", "2026")]
        assert (version_dir / "scene.tif").read_bytes() == b"scene"
    finally:
        unregister_fetcher("sentinel2")

    assert get_fetcher("sentinel2") is None
    # Кэш самостоятелен: после снятия регистрации данные остаются валидными.
    assert is_cached("sentinel2", "AOI_NEW", "2026", cache_root=cache_root)

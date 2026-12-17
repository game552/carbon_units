"""Тесты каталога данных и проверки провенанса (срез S6).

Проверяем загрузку ``app/data/file_catalog.csv``, проверку SHA-256 для всех
AOI и корректность статусов при порче/отсутствии файла. Данные в
``app/data`` не изменяются: для негативных сценариев используются копии
во временном каталоге ``tmp_path``.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from app.core.catalog import (
    CheckStatus,
    catalog_index,
    load_catalog,
    sha256_file,
    select_aoi,
    verify_catalog,
    verify_file,
)

# Все AOI, заявленные в каталоге проекта.
EXPECTED_AOIS = [
    "RU_MORDOVIA_03",
    "RU_MORDOVIA_04",
    "RU_TVER_01",
    "RU_VOLOGDA_02",
]


@pytest.fixture(scope="module")
def catalog(data_dir: Path) -> list[dict[str, str]]:
    """Каталог файлов, загруженный из app/data/file_catalog.csv."""
    return load_catalog(data_dir / "file_catalog.csv")


@pytest.fixture(scope="module")
def catalog_row(catalog: list[dict[str, str]]) -> dict[str, object]:
    """Запись каталога с типичным вложенным путём (используется в негативных тестах)."""
    rows = [
        row
        for row in catalog
        if row.get("relative_path") == "RU_TVER_01/CCI_Biomass_2015.tif"
    ]
    assert len(rows) == 1
    return rows[0]


def _copy_with_same_size(src: Path, dst: Path) -> bytearray:
    """Копирует файл и возвращает его байты для последующей порчи."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    return bytearray(dst.read_bytes())


# ----------------------- загрузка и выбор AOI -----------------------

@pytest.mark.requires_data
def test_catalog_loads_all_records(catalog: list[dict[str, str]]) -> None:
    """Каталог читается целиком и содержит обязательные для проверки колонки."""
    assert len(catalog) == 177
    for column in ("relative_path", "aoi_id", "size_bytes", "sha256"):
        assert column in catalog[0]
    assert len({row["relative_path"] for row in catalog}) == len(catalog)
    assert all(row.get("size_bytes") for row in catalog)
    assert all(row.get("sha256") for row in catalog)


@pytest.mark.requires_data
def test_select_aoi_switches_scope(catalog: list[dict[str, str]]) -> None:
    """Выбор AOI оставляет только его записи и отвергает неизвестный AOI."""
    for aoi_id in EXPECTED_AOIS:
        selected = select_aoi(catalog, aoi_id)
        assert len(selected) > 0
        assert all(row["aoi_id"] == aoi_id for row in selected)

    with pytest.raises(ValueError):
        select_aoi(catalog, "RU_UNKNOWN_99")


# ----------------------- позитивные проверки -----------------------

@pytest.mark.requires_data
def test_sha256_file(catalog_row: dict[str, object], data_dir: Path) -> None:
    """SHA-256 файла совпадает с записью каталога."""
    path = data_dir / catalog_row["relative_path"]
    assert sha256_file(path) == catalog_row["sha256"]


def test_sha256_cache_recomputes_after_file_change(tmp_path: Path) -> None:
    """Кэш хэшей учитывает изменение файла."""
    from app.core.catalog import sha256_file_with_size

    path = tmp_path / "changing.bin"
    path.write_bytes(b"first")
    first_hash, first_size = sha256_file_with_size(path)
    assert (first_hash, first_size) == (sha256_file_with_size(path))
    path.write_bytes(b"second-longer")
    second_hash, second_size = sha256_file_with_size(path)
    assert second_size != first_size
    assert second_hash != first_hash


@pytest.mark.requires_data
@pytest.mark.parametrize("aoi_id", EXPECTED_AOIS)
def test_each_aoi_catalog_records_ok(aoi_id: str, catalog: list[dict[str, str]],
                                     data_dir: Path) -> None:
    """Для каждого AOI все записи каталога проходят проверку провенанса."""
    report = verify_catalog(aoi_id, catalog=catalog, data_dir=data_dir)

    assert report.total == len(select_aoi(catalog, aoi_id))
    assert report.total > 0
    assert report.failed_count == 0
    assert report.ok
    assert report.by_status == {CheckStatus.OK.value: report.total}
    assert all(check.status is CheckStatus.OK for check in report.checks)


@pytest.mark.requires_data
def test_subdirectories_are_checked(catalog: list[dict[str, str]], data_dir: Path) -> None:
    """Записи из подкаталогов Sentinel2/ и MODIS/ реально проверяются и проходят."""
    report = verify_catalog("RU_MORDOVIA_03", catalog=catalog, data_dir=data_dir)
    checked = {check.relative_path for check in report.checks}

    assert any("/Sentinel2/" in path for path in checked)
    assert any("/MODIS/" in path for path in checked)
    assert len(checked) == report.total
    assert report.ok


@pytest.mark.requires_data
def test_all_aois_catalog_records_ok(catalog: list[dict[str, str]], data_dir: Path) -> None:
    """Без выбора AOI проверяются все записи каталога, включая общие файлы."""
    report = verify_catalog(catalog=catalog, data_dir=data_dir)

    assert report.aoi_id is None
    assert report.total == len(catalog)
    assert report.failed_count == 0
    assert report.ok


# ----------------------- негативные проверки -----------------------

@pytest.mark.requires_data
def test_corrupted_copy_sha_mismatch(catalog_row: dict[str, object], data_dir: Path,
                                     tmp_path: Path) -> None:
    """Порча одного байта в копии файла даёт статус sha_mismatch."""
    relative_path = str(catalog_row["relative_path"])
    target = tmp_path / relative_path
    payload = _copy_with_same_size(data_dir / relative_path, target)

    # Меняем один байт в середине — размер остаётся прежним.
    payload[len(payload) // 2] ^= 0xFF
    target.write_bytes(payload)

    check = verify_file(
        relative_path,
        expected_size=int(catalog_row["size_bytes"]),
        expected_sha256=str(catalog_row["sha256"]),
        data_dir=tmp_path,
    )

    assert check.status is CheckStatus.SHA_MISMATCH
    assert check.actual_size == int(catalog_row["size_bytes"])
    assert check.actual_sha256 is not None
    assert check.actual_sha256 != catalog_row["sha256"]


@pytest.mark.requires_data
def test_corrupted_copy_reported_by_catalog(catalog: list[dict[str, str]], data_dir: Path,
                                            tmp_path: Path) -> None:
    """Проверка по каталогу сообщает sha_mismatch для испорченной копии."""
    rows = [
        row
        for row in catalog
        if row.get("relative_path") == "RU_TVER_01/CCI_Biomass_2015.tif"
    ]
    relative_path = str(rows[0]["relative_path"])
    target = tmp_path / relative_path
    payload = _copy_with_same_size(data_dir / relative_path, target)
    payload[0] ^= 0xFF
    target.write_bytes(payload)

    report = verify_catalog(catalog=rows, data_dir=tmp_path)

    assert report.total == 1
    assert report.failed_count == 1
    assert not report.ok
    assert report.checks[0].status is CheckStatus.SHA_MISMATCH


@pytest.mark.requires_data
def test_missing_file(catalog_row: dict[str, object], tmp_path: Path) -> None:
    """Отсутствующий файл получает статус missing без чтения SHA-256."""
    check = verify_file(
        str(catalog_row["relative_path"]),
        expected_size=int(catalog_row["size_bytes"]),
        expected_sha256=str(catalog_row["sha256"]),
        data_dir=tmp_path,
    )

    assert check.status is CheckStatus.MISSING
    assert check.actual_size is None
    assert check.actual_sha256 is None


@pytest.mark.requires_data
def test_size_mismatch(catalog_row: dict[str, object], data_dir: Path, tmp_path: Path) -> None:
    """Файл другого размера получает статус size_mismatch до расчёта SHA-256."""
    relative_path = str(catalog_row["relative_path"])
    target = tmp_path / relative_path
    payload = _copy_with_same_size(data_dir / relative_path, target)
    target.write_bytes(payload[:-1])  # усекаем один байт

    check = verify_file(
        relative_path,
        expected_size=int(catalog_row["size_bytes"]),
        expected_sha256=str(catalog_row["sha256"]),
        data_dir=tmp_path,
    )

    assert check.status is CheckStatus.SIZE_MISMATCH
    assert check.actual_size == int(catalog_row["size_bytes"]) - 1
    assert check.actual_sha256 is None


def test_catalog_index_skips_empty_relative_path() -> None:
    """catalog_index отбрасывает записи без relative_path (None/NaN/пустая строка)."""
    records = [
        {"relative_path": "a.tif", "sha256": "x"},
        {"relative_path": None, "sha256": "y"},
        {"relative_path": float("nan"), "sha256": "z"},
        {"relative_path": "", "sha256": "w"},
    ]
    assert set(catalog_index(records)) == {"a.tif"}


def test_catalog_index_rejects_non_list() -> None:
    """Словарь не список записей: понятный TypeError."""
    row = {"relative_path": "RU_TVER_01/CCI_Biomass_2015.tif", "sha256": "x"}
    with pytest.raises(TypeError):
        catalog_index(row)


def test_path_traversal_rejected(tmp_path: Path) -> None:
    """Путь за пределы каталога данных даёт статус invalid_path и не читается."""
    base = tmp_path / "data"
    base.mkdir()
    # Файл реально существует рядом с базой: без проверки он был бы прочитан.
    (tmp_path / "secret").write_bytes(b"secret")

    check = verify_file(
        "../secret",
        expected_size=6,
        expected_sha256="0" * 64,
        data_dir=base,
    )

    assert check.status is CheckStatus.INVALID_PATH
    assert check.actual_size is None
    assert check.actual_sha256 is None

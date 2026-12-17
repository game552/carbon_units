"""Тесты резервного копирования SQLite (без сети и app/data)."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from scripts import backup_db


def _make_db(path: Path) -> None:
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO items (value) VALUES ('ok')")
        conn.commit()


def test_backup_database_copies_and_verifies(tmp_path: Path) -> None:
    source = tmp_path / "app.db"
    _make_db(source)
    out_dir = tmp_path / "backups"

    target = backup_db.backup_database(source, out_dir)

    assert target.is_file()
    assert target.name.startswith("app-")
    with closing(sqlite3.connect(target)) as conn:
        assert conn.execute("SELECT value FROM items").fetchone() == ("ok",)


def test_backup_database_prunes_old_copies(tmp_path: Path) -> None:
    source = tmp_path / "app.db"
    _make_db(source)
    out_dir = tmp_path / "backups"
    out_dir.mkdir()
    old = out_dir / "app-20200101-000000.db"
    old.write_bytes(b"old")
    now = 1_800_000_000.0
    os.utime(old, (now - 40 * 86400, now - 40 * 86400))

    target = backup_db.backup_database(source, out_dir, keep_days=30, now=now)

    assert target.is_file()
    assert not old.exists()


def test_backup_database_rejects_missing_source(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        backup_db.backup_database(tmp_path / "missing.db", tmp_path / "backups")


def test_main_with_non_sqlite_url_returns_error(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://user@localhost/db")
    assert backup_db.main(["--out-dir", str(tmp_path)]) == 2


def _make_app_db(path: Path) -> None:
    with closing(sqlite3.connect(path)) as conn:
        for table in backup_db.CORE_TABLES:
            conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
        conn.commit()


def test_verify_backup_checks_integrity_and_tables(tmp_path: Path) -> None:
    source = tmp_path / "app.db"
    _make_app_db(source)
    target = backup_db.backup_database(source, tmp_path / "backups")

    info = backup_db.verify_backup(target)
    assert info["tables"] >= len(backup_db.CORE_TABLES)
    assert backup_db.main(["--verify-backup", str(target)]) == 0

    broken = tmp_path / "broken.db"
    broken.write_bytes(b"not sqlite")
    assert backup_db.main(["--verify-backup", str(broken)]) == 2


def test_verify_backup_rejects_missing_tables(tmp_path: Path) -> None:
    source = tmp_path / "app.db"
    _make_db(source)
    target = backup_db.backup_database(source, tmp_path / "backups")
    with pytest.raises(RuntimeError, match="обязательных таблиц"):
        backup_db.verify_backup(target)


def _make_app_db_with_rows(path: Path) -> None:
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE aoi (id INTEGER PRIMARY KEY)")
        conn.execute("CREATE TABLE calc (id INTEGER PRIMARY KEY)")
        conn.execute("CREATE TABLE job (id INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO calc (id) VALUES (1)")
        conn.commit()


def test_restore_backup_replaces_db_and_removes_wal(tmp_path: Path) -> None:
    from scripts import restore_db

    source = tmp_path / "app.db"
    _make_app_db_with_rows(source)
    target = backup_db.backup_database(source, tmp_path / "backups")

    with closing(sqlite3.connect(source)) as conn:
        conn.execute("INSERT INTO calc (id) VALUES (2)")
        conn.commit()
    wal = Path(str(source) + "-wal")
    shm = Path(str(source) + "-shm")
    wal.write_bytes(b"old-wal")
    shm.write_bytes(b"old-shm")

    # Без --force существующая БД не перезаписывается.
    assert restore_db.main(["--backup", str(target), "--db", str(source)]) == 2
    assert (
        restore_db.main(
            ["--backup", str(target), "--db", str(source), "--force"]
        )
        == 2
    )

    restored = restore_db.restore_backup(
        target, source, force=True, stop_services_confirmed=True
    )

    assert restored == source
    assert not wal.exists() and not shm.exists()
    with closing(sqlite3.connect(source)) as conn:
        ids = [row[0] for row in conn.execute("SELECT id FROM calc ORDER BY id")]
        assert ids == [1]
    assert (
        restore_db.main(
            [
                "--backup",
                str(target),
                "--db",
                str(source),
                "--force",
                "--stop-services-confirmed",
            ]
        )
        == 0
    )


def test_restore_backup_refuses_locked_db(tmp_path: Path) -> None:
    from scripts import restore_db

    source = tmp_path / "app.db"
    _make_app_db_with_rows(source)
    target = backup_db.backup_database(source, tmp_path / "backups")

    conn = sqlite3.connect(source)
    try:
        conn.execute("BEGIN IMMEDIATE")
        with pytest.raises(RuntimeError, match="занята"):
            restore_db.restore_backup(
                target, source, force=True, stop_services_confirmed=True
            )
    finally:
        conn.rollback()
        conn.close()


def test_restore_backup_missing_file_returns_error(tmp_path: Path) -> None:
    from scripts import restore_db

    assert (
        restore_db.main(
            [
                "--backup",
                str(tmp_path / "missing.db"),
                "--db",
                str(tmp_path / "app.db"),
            ]
        )
        == 2
    )

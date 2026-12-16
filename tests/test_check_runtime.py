"""Тесты проверки эксплуатационного состояния ``scripts/check_runtime.py``."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from scripts import check_runtime


def _make_job_db(path: Path, failed: int = 0) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "CREATE TABLE job "
            "(job_id TEXT, status TEXT, created_at TEXT, finished_at TEXT)"
        )
        for index in range(failed):
            conn.execute(
                "INSERT INTO job VALUES (?, 'failed', datetime('now'), datetime('now'))",
                (f"j{index}",),
            )
        conn.commit()
    finally:
        conn.close()


def test_check_runtime_reports_failed_jobs(tmp_path: Path) -> None:
    db_path = tmp_path / "app.db"
    _make_job_db(db_path, failed=2)
    url = f"sqlite:///{db_path.as_posix()}"

    bad = check_runtime.main(
        [
            "--var-dir",
            str(tmp_path),
            "--database-url",
            url,
            "--min-free-mb",
            "0",
            "--max-failed-jobs",
            "1",
        ]
    )
    assert bad == 1

    good = check_runtime.main(
        [
            "--var-dir",
            str(tmp_path),
            "--database-url",
            url,
            "--min-free-mb",
            "0",
            "--max-failed-jobs",
            "5",
        ]
    )
    assert good == 0


def test_check_runtime_ignores_old_failed_jobs(tmp_path: Path) -> None:
    """Старые failed-задания вне окна не дают ложной тревоги."""
    db_path = tmp_path / "app.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE job "
            "(job_id TEXT, status TEXT, created_at TEXT, finished_at TEXT)"
        )
        conn.execute(
            "INSERT INTO job VALUES ('old', 'failed', "
            "'2020-01-01 00:00:00', '2020-01-01 00:00:00')"
        )
        conn.commit()
    finally:
        conn.close()
    url = f"sqlite:///{db_path.as_posix()}"
    code = check_runtime.main(
        [
            "--var-dir",
            str(tmp_path),
            "--database-url",
            url,
            "--min-free-mb",
            "0",
            "--max-failed-jobs",
            "0",
        ]
    )
    assert code == 0


def test_check_runtime_missing_db_returns_error(tmp_path: Path) -> None:
    url = f"sqlite:///{(tmp_path / 'missing.db').as_posix()}"
    code = check_runtime.main(
        ["--var-dir", str(tmp_path), "--database-url", url, "--min-free-mb", "0"]
    )
    assert code == 2


def test_check_runtime_truncated_requests_is_problem(tmp_path: Path) -> None:
    """Обрыв обхода var/requests — проблема, даже если порог МБ не превышен."""
    db_path = tmp_path / "app.db"
    _make_job_db(db_path, failed=0)
    requests_dir = tmp_path / "requests"
    requests_dir.mkdir()
    (requests_dir / "a.tif").write_bytes(b"a")
    (requests_dir / "b.tif").write_bytes(b"b")
    url = f"sqlite:///{db_path.as_posix()}"
    code = check_runtime.main(
        [
            "--var-dir",
            str(tmp_path),
            "--database-url",
            url,
            "--min-free-mb",
            "0",
            "--max-failed-jobs",
            "0",
            "--max-requests-entries",
            "1",
        ]
    )
    assert code == 1

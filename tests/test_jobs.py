"""Тесты асинхронных заданий расчёта (E4).

Воркер в тестах выключен (см. ``conftest``); жизненный цикл репозитория и
``run_once`` проверяются напрямую на in-memory SQLite с подменой
``calculate_and_save``.
"""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.api import main as api_main
from app.core import settings
from app.db import repository


@pytest.fixture()
def payload() -> dict:
    """Минимальное корректное тело расчёта для задания."""
    return {
        "geometry": {
            "type": "Polygon",
            "coordinates": [
                [[30.0, 56.0], [40.0, 56.0], [40.0, 60.0], [30.0, 60.0], [30.0, 56.0]]
            ],
        },
        "year_start": 2019,
        "year_end": 2029,
        "aoi_ids": ["RU_TVER_01"],
    }


def test_worker_disabled_in_tests() -> None:
    """Conftest выставляет ``JOB_WORKER_ENABLED=0`` — фоновый поток не стартует."""
    assert settings.job_worker_enabled() is False


def test_create_get_list_job(session_factory, payload) -> None:
    """Создание, чтение и список заданий: новые сверху, total корректен."""
    with session_factory() as session:
        first = repository.create_job(payload, session=session)
        session.commit()
        second = repository.create_job(payload, session=session)
        session.commit()

    assert first["status"] == "queued"
    assert first["calc_id"] is None and first["error"] is None

    with session_factory() as session:
        from sqlalchemy import event

        statements: list[str] = []

        def _collect(_conn, _cursor, statement, _params, _context, _many):
            if statement.lstrip().upper().startswith("SELECT"):
                statements.append(statement)

        engine = session.get_bind()
        event.listen(engine, "before_cursor_execute", _collect)
        try:
            items, total = repository.list_jobs(session=session)
        finally:
            event.remove(engine, "before_cursor_execute", _collect)
        assert all("request_json" not in statement for statement in statements)
        got = repository.get_job(first["job_id"], session=session)
        assert got is not None
        assert json.loads(got["request_json"]) == payload

    assert total == 2
    assert {item["job_id"] for item in items} == {
        first["job_id"],
        second["job_id"],
    }
    # Список не тянет тяжёлый request_json.
    assert all("request_json" not in item for item in items)

    with session_factory() as session:
        assert repository.get_job("unknown", session=session) is None


def test_claim_finish_and_requeue(session_factory, payload) -> None:
    """Claim переводит в running, finish — в ok/failed, requeue возвращает."""
    with session_factory() as session:
        first = repository.create_job(payload, session=session)
        second = repository.create_job(payload, session=session)
        session.commit()

        claimed_first = repository.claim_next_job(session=session)
        claimed_second = repository.claim_next_job(session=session)
        assert {claimed_first["job_id"], claimed_second["job_id"]} == {
            first["job_id"],
            second["job_id"],
        }
        assert claimed_first["status"] == "running"
        assert claimed_first["started_at"] is not None
        assert repository.claim_next_job(session=session) is None

        done = repository.finish_job(
            first["job_id"], calc_id="calc-1", session=session
        )
        assert done is not None
        assert done["status"] == "ok"
        assert done["calc_id"] == "calc-1"
        assert done["finished_at"] is not None

        failed = repository.finish_job(
            second["job_id"], error="boom", session=session
        )
        assert failed is not None
        assert failed["status"] == "failed"
        assert failed["error"] == "boom"
        session.commit()

    # Новое задание + «зависшее» running -> requeue.
    with session_factory() as session:
        stuck = repository.create_job(payload, session=session)
        session.commit()
        repository.claim_next_job(session=session)
        session.commit()

        assert repository.requeue_running(session=session) == 1
        session.commit()
        again = repository.get_job(stuck["job_id"], session=session)
        assert again["status"] == "queued"
        assert again["started_at"] is None


def test_finish_job_is_conditional_on_running(session_factory, payload) -> None:
    """Повторное завершение уже терминального задания статус не переворачивает."""
    with session_factory() as session:
        job = repository.create_job(payload, session=session)
        session.commit()
        repository.claim_next_job(session=session)
        session.commit()
        first = repository.finish_job(
            job["job_id"], error="остановка сервиса", session=session
        )
        session.commit()
        assert first is not None and first["status"] == "failed"

        second = repository.finish_job(
            job["job_id"], calc_id=str(uuid4()), session=session
        )
        session.commit()
        assert second is None
        got = repository.get_job(job["job_id"], session=session)
    assert got["status"] == "failed"
    assert got["calc_id"] is None


def test_run_once_empty_queue(session_factory) -> None:
    """Пустая очередь: ``run_once`` возвращает False."""
    assert api_main.run_once(session_factory=session_factory) is False


def test_run_once_success(session_factory, monkeypatch, payload) -> None:
    """Успешный прогон: задание становится ``ok`` с ``calc_id`` отчёта."""
    with session_factory() as session:
        job = repository.create_job(payload, session=session)
        session.commit()

    seen = {}
    calc_id = uuid4()

    def fake_calculate(request, session, **options):
        seen["years"] = (request.year_start, request.year_end)
        seen["options"] = options
        return SimpleNamespace(calc_id=calc_id)

    monkeypatch.setattr(api_main, "calculate_and_save", fake_calculate)

    assert api_main.run_once(session_factory=session_factory) is True
    assert seen["years"] == (2019, 2029)
    assert seen["options"] == {
        "max_area_ha": settings.remote_max_area_ha_async(),
        "max_parts": settings.remote_max_parts_async(),
        "max_tiles": settings.remote_max_tiles_async(),
    }

    with session_factory() as session:
        got = repository.get_job(job["job_id"], session=session)
    assert got["status"] == "ok"
    assert got["calc_id"] == str(calc_id)
    assert got["error"] is None


def test_run_once_failure(session_factory, monkeypatch, payload) -> None:
    """Сбой расчёта: задание становится ``failed`` с текстом ошибки."""
    with session_factory() as session:
        job = repository.create_job(payload, session=session)
        session.commit()

    def failing_calculate(request, session, **options):
        raise RuntimeError("boom")

    monkeypatch.setattr(api_main, "calculate_and_save", failing_calculate)

    assert api_main.run_once(session_factory=session_factory) is True

    with session_factory() as session:
        got = repository.get_job(job["job_id"], session=session)
    assert got["status"] == "failed"
    assert "boom" in got["error"]
    assert got["calc_id"] is None


def test_async_api_lifecycle(client, payload, monkeypatch) -> None:
    """``POST /calculate/async`` -> ``GET /jobs/{id}`` -> ``GET /jobs``."""
    monkeypatch.setenv("JOB_WORKER_ENABLED", "1")
    created = client.post("/calculate/async", json=payload)
    assert created.status_code == 202
    body = created.json()
    assert body["status"] == "queued"
    job_id = body["job_id"]

    got = client.get(f"/jobs/{job_id}")
    assert got.status_code == 200
    data = got.json()
    assert data["job_id"] == job_id
    assert data["status"] == "queued"
    assert data["calc_id"] is None
    assert data["started_at"] is None and data["finished_at"] is None

    listed = client.get("/jobs", params={"limit": 10, "offset": 0})
    assert listed.status_code == 200
    page = listed.json()
    assert page["total"] == 1
    assert page["items"][0]["job_id"] == job_id


def test_async_api_disabled_worker_503(client, payload) -> None:
    """Выключенный воркер не принимает задания (503), а не копит очередь."""
    assert client.post("/calculate/async", json=payload).status_code == 503


def test_async_api_unknown_job_404(client) -> None:
    """Неизвестный ``job_id`` — 404."""
    assert client.get("/jobs/unknown").status_code == 404


def test_async_api_validates_request(client, payload) -> None:
    """Невалидный период отклоняется той же валидацией (422), задание не создаётся."""
    invalid = dict(payload, year_start=2029, year_end=2029)
    assert client.post("/calculate/async", json=invalid).status_code == 422
    page = client.get("/jobs").json()
    assert page["total"] == 0


def test_run_once_marks_failed_report_as_failed(session_factory, monkeypatch, payload):
    """Отчёт ``failed`` не должен выглядеть как успешная job."""
    with session_factory() as session:
        job = repository.create_job(payload, session=session)
        session.commit()

    calc_id = uuid4()

    def fake_calculate(request, session, **options):
        return SimpleNamespace(
            calc_id=calc_id,
            status=SimpleNamespace(value="failed"),
            status_reason="нет пересечения",
        )

    monkeypatch.setattr(api_main, "calculate_and_save", fake_calculate)
    assert api_main.run_once(session_factory=session_factory) is True

    with session_factory() as session:
        got = repository.get_job(job["job_id"], session=session)
    assert got["status"] == "failed"
    assert got["calc_id"] == str(calc_id)
    assert got["error"] == "нет пересечения"


def test_run_once_redacts_path_and_sas(session_factory, monkeypatch, payload):
    """В ``job.error`` нет абсолютных путей и SAS-параметров (полный текст в логе)."""
    with session_factory() as session:
        job = repository.create_job(payload, session=session)
        session.commit()

    def failing_calculate(request, session, **options):
        raise RuntimeError(
            r"не удалось прочитать C:\very\private\window.tif: "
            "https://example.org/tile.tif?sv=2024&sig=TOPSECRET"
        )

    monkeypatch.setattr(api_main, "calculate_and_save", failing_calculate)
    assert api_main.run_once(session_factory=session_factory) is True

    with session_factory() as session:
        got = repository.get_job(job["job_id"], session=session)
    assert got["status"] == "failed"
    assert "window.tif" in got["error"]
    assert "very" not in got["error"]
    assert "TOPSECRET" not in got["error"]
    assert "sig=" not in got["error"]


def test_run_once_tracks_current_job_state(session_factory, monkeypatch, payload):
    """Пока идёт расчёт, состояние воркера содержит ``job_id``; после — ``None``."""
    with session_factory() as session:
        job = repository.create_job(payload, session=session)
        session.commit()

    state = api_main._WorkerState()
    seen = {}

    def fake_calculate(request, session, **options):
        seen["current"] = state.current_job_id
        return SimpleNamespace(calc_id=uuid4())

    monkeypatch.setattr(api_main, "calculate_and_save", fake_calculate)
    assert api_main.run_once(session_factory=session_factory, state=state) is True

    assert seen["current"] == job["job_id"]
    assert state.current_job_id is None


def test_lifespan_marks_unfinished_job_failed(monkeypatch):
    """Незавершённое задание при остановке помечается ``failed``, не ``queued``."""
    stop = threading.Event()
    state = api_main._WorkerState()
    state.current_job_id = "job-stuck"

    class AliveThread:
        """Поток, который не успевает остановиться за таймаут."""

        def __init__(self) -> None:
            self.timeout: float | None = None

        def join(self, timeout: float | None = None) -> None:
            self.timeout = timeout

        def is_alive(self) -> bool:
            return True

    thread = AliveThread()
    monkeypatch.setattr(
        api_main, "_start_job_worker", lambda: (stop, thread, state)
    )
    monkeypatch.setenv("JOB_SHUTDOWN_TIMEOUT", "0.5")

    calls = []
    monkeypatch.setattr(
        repository,
        "finish_job",
        lambda job_id, error=None, session=None: calls.append((job_id, error)),
    )

    with TestClient(api_main.app):
        pass

    assert stop.is_set()
    assert thread.timeout == 0.5
    assert calls == [("job-stuck", "остановка сервиса")]

"""Тесты анонимных браузерных сессий и изоляции расчётов."""

from __future__ import annotations

import copy
import time
from typing import Any

from fastapi.testclient import TestClient

from app.api import deps
from app.api.main import app


def test_session_cookie_is_issued_on_first_request(client: TestClient) -> None:
    """Первый запрос получает HttpOnly cookie анонимной сессии."""
    response = client.get("/calcs")

    assert response.status_code == 200
    header = response.headers.get("set-cookie", "")
    assert "bu_session=" in header
    assert "HttpOnly" in header
    assert "samesite=lax" in header.lower()


def test_session_cookie_secure_flag_from_env(
    client: TestClient, monkeypatch
) -> None:
    """SESSION_COOKIE_SECURE=1 добавляет флаг Secure."""
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "1")
    other = TestClient(app)
    try:
        response = other.get("/calcs")
    finally:
        other.close()

    assert "Secure" in response.headers.get("set-cookie", "")


def test_other_session_cannot_read_calc(
    client: TestClient, valid_payload: dict[str, Any]
) -> None:
    """Чужой браузер не видит расчёт по calc_id и в истории."""
    created = client.post("/calculate", json=valid_payload).json()
    calc_id = created["calc_id"]

    other = TestClient(app)
    try:
        assert other.get(f"/calc/{calc_id}").status_code == 404
        assert other.get("/calcs").json()["total"] == 0
        assert other.get("/analytics/summary").json()["calcs_total"] == 0
    finally:
        other.close()

    assert client.get(f"/calc/{calc_id}").status_code == 200


def test_other_session_has_own_history(
    client: TestClient, valid_payload: dict[str, Any]
) -> None:
    """Вторая сессия видит только свои расчёты."""
    first = client.post("/calculate", json=valid_payload).json()
    second_payload = copy.deepcopy(valid_payload)
    second_payload["year_end"] = 2030

    other = TestClient(app)
    try:
        second = other.post("/calculate", json=second_payload).json()
        assert second["calc_id"] != first["calc_id"]
        other_items = other.get("/calcs").json()["items"]
        assert [item["calc_id"] for item in other_items] == [second["calc_id"]]
    finally:
        other.close()

    own_items = client.get("/calcs").json()["items"]
    assert [item["calc_id"] for item in own_items] == [first["calc_id"]]


def test_other_session_cannot_read_job(
    client: TestClient,
    valid_payload: dict[str, Any],
    monkeypatch,
) -> None:
    """Задания тоже изолированы по сессии."""
    monkeypatch.setenv("JOB_WORKER_ENABLED", "1")
    created = client.post("/calculate/async", json=valid_payload).json()
    job_id = created["job_id"]

    other = TestClient(app)
    try:
        assert other.get(f"/jobs/{job_id}").status_code == 404
        assert other.get("/jobs").json()["total"] == 0
    finally:
        other.close()

    assert client.get(f"/jobs/{job_id}").status_code == 200


def test_cross_origin_post_is_rejected(client: TestClient) -> None:
    """POST с чужим Origin отклоняется до выполнения расчёта."""
    client.get("/calcs")
    response = client.post(
        "/calculate/async",
        json={},
        headers={"Origin": "https://evil.example"},
    )
    assert response.status_code == 403


def test_same_host_different_port_is_allowed(
    client: TestClient,
    valid_payload: dict[str, Any],
    monkeypatch,
) -> None:
    """Vite/dev-прокси меняет порт Host, но hostname тот же — POST разрешён."""
    monkeypatch.setenv("JOB_WORKER_ENABLED", "1")
    response = client.post(
        "/calculate/async",
        json=valid_payload,
        headers={"Origin": "http://testserver:5173"},
    )
    assert response.status_code == 202


def test_expired_session_cookie_is_rejected(client: TestClient) -> None:
    """Просроченная подписанная cookie не принимается сервером."""
    token = deps._new_session_token()
    expired = deps._encode_cookie(token, int(time.time()) - 10)
    response = client.get(
        "/calcs",
        headers={"Cookie": f"{deps.SESSION_COOKIE_NAME}={expired}"},
    )
    assert response.status_code == 200
    assert "bu_session=" in response.headers.get("set-cookie", "")


def test_tampered_session_cookie_is_rejected(client: TestClient) -> None:
    """Подделанная подпись cookie заменяется новой сессией."""
    token = deps._new_session_token()
    value = deps._encode_cookie(token, int(time.time()) + 3600)
    tampered = value[:-1] + ("0" if value[-1] != "0" else "1")
    response = client.get(
        "/calcs",
        headers={"Cookie": f"{deps.SESSION_COOKIE_NAME}={tampered}"},
    )
    assert response.status_code == 200
    assert "bu_session=" in response.headers.get("set-cookie", "")


def test_async_queue_limit_per_session(
    client: TestClient,
    valid_payload: dict[str, Any],
    monkeypatch,
) -> None:
    """После лимита активных заданий сессия получает 429."""
    monkeypatch.setenv("JOB_WORKER_ENABLED", "1")
    monkeypatch.setenv("MAX_QUEUED_JOBS_PER_SESSION", "1")
    first = client.post("/calculate/async", json=valid_payload)
    second = client.post("/calculate/async", json=valid_payload)
    assert first.status_code == 202
    assert second.status_code == 429


def test_legacy_rows_without_session_are_hidden(
    client: TestClient,
    session_factory,
) -> None:
    """Старые строки без session_hash не видны анонимной сессии."""
    from app.db import repository

    report = {
        "schema_version": "1.2",
        "input": {
            "geometry": None,
            "year_start": 2019,
            "year_end": 2024,
            "aoi_ids": ["RU_TVER_01"],
            "area_ha": 10.0,
        },
        "params": {"cf_agb": 0.5},
        "status": "ok",
        "units": {"potential_units": 1},
    }
    with session_factory() as session:
        calc_id = repository.save_calc(report, session=session)
        session.commit()

    assert client.get(f"/calc/{calc_id}").status_code == 404
    assert client.get("/calcs").json()["total"] == 0

def test_valid_session_cookie_is_refreshed(client: TestClient) -> None:
    """Валидная cookie продлевает срок действия и сохраняет тот же токен."""
    token = deps._new_session_token()
    old_expiry = int(time.time()) + 10
    response = client.get(
        "/calcs",
        headers={
            "Cookie": f"{deps.SESSION_COOKIE_NAME}="
            f"{deps._encode_cookie(token, old_expiry)}"
        },
    )
    assert response.status_code == 200
    header = response.headers.get("set-cookie", "")
    assert f"{deps.SESSION_COOKIE_NAME}={token}." in header
    value = header.split(";", 1)[0].split("=", 1)[1]
    new_expiry = int(value.split(".")[1])
    assert new_expiry > old_expiry


def test_session_secret_survives_restart_from_file(
    tmp_path, monkeypatch
) -> None:
    """Без SESSION_SECRET секрет хранится в var/session_secret и переживает рестарт."""
    monkeypatch.setenv("SESSION_SECRET", "")
    monkeypatch.setattr(deps, "RUNTIME_DIR", tmp_path)
    monkeypatch.setattr(deps, "_FILE_SECRET", None)

    token = deps._new_session_token()
    expiry = int(time.time()) + 3600
    first_cookie = deps._encode_cookie(token, expiry)
    assert (tmp_path / deps.SESSION_SECRET_FILENAME).is_file()

    # Имитация рестарта процесса: кэш секрета сброшен, файл на месте.
    monkeypatch.setattr(deps, "_FILE_SECRET", None)
    assert deps._encode_cookie(token, expiry) == first_cookie

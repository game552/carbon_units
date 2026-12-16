"""Тесты необязательной HTTP Basic аутентификации API."""

from __future__ import annotations

import base64
from typing import Any

from fastapi.testclient import TestClient


def _basic(user: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {token}"}


def test_auth_disabled_by_default(client: TestClient) -> None:
    assert client.get("/calcs").status_code == 200


def test_auth_rejects_missing_and_wrong_credentials(
    client: TestClient, monkeypatch
) -> None:
    monkeypatch.setenv("API_AUTH_USER", "tester")
    monkeypatch.setenv("API_AUTH_PASSWORD", "secret")

    missing = client.get("/calcs")
    assert missing.status_code == 401
    assert "Basic" in missing.headers.get("www-authenticate", "")

    assert client.get("/calcs", headers=_basic("tester", "wrong")).status_code == 401
    assert client.get("/calcs", headers=_basic("other", "secret")).status_code == 401
    assert client.get("/calcs", headers=_basic("tester", "secret")).status_code == 200


def test_auth_keeps_health_open(client: TestClient, monkeypatch) -> None:
    monkeypatch.setenv("API_AUTH_USER", "tester")
    monkeypatch.setenv("API_AUTH_PASSWORD", "secret")

    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_auth_protects_post_routes(
    client: TestClient, valid_payload: dict[str, Any], monkeypatch
) -> None:
    monkeypatch.setenv("API_AUTH_USER", "tester")
    monkeypatch.setenv("API_AUTH_PASSWORD", "secret")

    assert client.post("/calculate", json=valid_payload).status_code == 401
    response = client.post(
        "/calculate", json=valid_payload, headers=_basic("tester", "secret")
    )
    assert response.status_code == 200

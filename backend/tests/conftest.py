"""Shared fixtures for Agent Board backend tests."""

from __future__ import annotations

from pathlib import Path
from typing import Iterator

import pytest
from fastapi.testclient import TestClient

from app import database
from app.main import app


@pytest.fixture()
def test_db_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_file = tmp_path / "test-agent-board.db"
    monkeypatch.setenv("DB_PATH", str(db_file))
    monkeypatch.setattr(database, "DB_PATH", str(db_file))
    return db_file


@pytest.fixture()
def client(test_db_path: Path) -> Iterator[TestClient]:
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def admin_headers(client: TestClient) -> dict[str, str]:
    resp = client.post(
        "/api/v1/auth/setup",
        json={"username": "alice", "password": "strong-test-password"},
    )
    assert resp.status_code == 201, resp.text
    token = resp.json()["token"]
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture()
def project_id(client: TestClient, admin_headers: dict[str, str]) -> int:
    resp = client.post(
        "/api/v1/projects/",
        json={"name": "Audit Test Project", "slug": "audit-test-project"},
        headers=admin_headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


@pytest.fixture()
def agent_info(client: TestClient, admin_headers: dict[str, str]) -> dict:
    resp = client.post(
        "/api/v1/agents/register",
        json={"name": "rahul", "display_name": "Rahul"},
        headers=admin_headers,
    )
    assert resp.status_code == 201, resp.text
    payload = resp.json()
    agent = payload.get("agent", payload)
    return {**agent, "api_key": payload["api_key"]}


@pytest.fixture()
def sprint_id(
    client: TestClient,
    admin_headers: dict[str, str],
    project_id: int,
) -> int:
    resp = client.post(
        "/api/v1/sprints/",
        json={"name": "Sprint 1", "project_id": project_id},
        headers=admin_headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]

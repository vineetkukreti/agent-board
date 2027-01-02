"""Shared pytest fixtures for Agent Board backend tests."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import database
from app.main import app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """Return a TestClient wired to an isolated temporary SQLite database."""
    db_file = tmp_path / "test-agent-board.db"
    monkeypatch.setenv("DB_PATH", str(db_file))
    monkeypatch.setattr(database, "DB_PATH", str(db_file))

    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def admin_headers(client: TestClient) -> dict[str, str]:
    """Create the initial admin user and return Authorization headers."""
    resp = client.post(
        "/api/v1/auth/setup",
        json={"username": "testadmin", "password": "test-password-123"},
    )
    assert resp.status_code == 201, resp.text
    token = resp.json()["token"]
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture()
def seed_project_and_agent(client: TestClient, admin_headers: dict[str, str]) -> dict:
    """Create a sample project and registered agent for ticket tests."""
    proj_resp = client.post(
        "/api/v1/projects/",
        json={"name": "Withdrawal Demo", "slug": "withdrawal-demo"},
        headers=admin_headers,
    )
    assert proj_resp.status_code == 201, proj_resp.text
    project = proj_resp.json()

    agent_resp = client.post(
        "/api/v1/agents/register",
        json={"name": "cleanup-bot", "display_name": "Cleanup Bot"},
        headers=admin_headers,
    )
    assert agent_resp.status_code == 201, agent_resp.text
    agent_data = agent_resp.json()

    return {
        "project": project,
        "agent": agent_data["agent"],
        "agent_headers": {"Authorization": f"Bearer {agent_data['api_key']}"},
    }

from __future__ import annotations

from pathlib import Path
import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture
def isolated_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the app at a fresh temporary SQLite DB for each test."""
    db_path = tmp_path / "test-agent-board.db"
    monkeypatch.setenv("DB_PATH", str(db_path))
    monkeypatch.setenv("BURNDOWN_SNAPSHOT_ENABLED", "false")
    return db_path


@pytest.fixture
def client(isolated_db: Path):
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def admin_headers(client: TestClient) -> dict[str, str]:
    resp = client.post(
        "/api/v1/auth/setup",
        json={
            "username": "testadmin",
            "password": "test-password-123",
            "display_name": "Test Admin",
        },
    )
    assert resp.status_code == 201, resp.text
    token = resp.json()["token"]
    return {"Authorization": f"Bearer {token}"}

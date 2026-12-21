"""Test fixtures: an isolated temporary SQLite DB per test session.

DB_PATH must be set before any ``app`` module is imported, because
``app.database`` reads it at import time.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="agent-board-test-")
os.environ["DB_PATH"] = str(Path(_TMP) / "test.db")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.middleware.auth import create_session  # noqa: E402


@pytest.fixture(scope="session")
def client():
    with TestClient(app) as c:  # runs lifespan -> init_db()
        token = create_session(admin_id=1, username="test-admin", role="admin")
        c.headers.update({"Authorization": f"Bearer {token}"})
        yield c


@pytest.fixture(scope="session")
def project_id(client):
    db = sqlite3.connect(os.environ["DB_PATH"])
    cur = db.execute(
        "INSERT INTO projects (name, slug) VALUES ('Test Project', 'test-project-fixture')"
    )
    db.commit()
    pid = cur.lastrowid
    db.close()
    return pid


@pytest.fixture
def make_ticket(client, project_id):
    def _make(status: str = "todo") -> dict:
        r = client.post(
            "/api/v1/tickets/",
            json={"title": f"t-{status}", "project_id": project_id, "status": status},
        )
        assert r.status_code == 201, r.text
        return r.json()
    return _make


def db_row(ticket_id: int) -> sqlite3.Row:
    db = sqlite3.connect(os.environ["DB_PATH"])
    db.row_factory = sqlite3.Row
    row = db.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
    db.close()
    return row

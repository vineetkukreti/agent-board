"""Shared fixtures: every test runs against its own throwaway SQLite file."""

from __future__ import annotations

import os
import sqlite3
import tempfile
from types import SimpleNamespace

# app.database reads DB_PATH at import time. Point it away from the real
# database before anything under app/ is imported; each test then gets its own.
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="agent-board-test-"), "import.db")

import pytest
from fastapi.testclient import TestClient

from app import database
from app.main import app
from app.middleware.auth import create_session, hash_api_key

API_KEY = "test-agent-key"
OTHER_API_KEY = "test-other-agent-key"


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = str(tmp_path / "board.db")
    monkeypatch.setattr(database, "DB_PATH", path)
    monkeypatch.setenv("DB_PATH", path)  # the session store reads the env var
    monkeypatch.delenv("GITHUB_WEBHOOK_SECRET", raising=False)
    return path


@pytest.fixture
def client(db_path):
    """API client with no credentials; pass ``headers=board.auth[...]``."""
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


@pytest.fixture
def board(client, db_path):
    """Direct SQL access plus credentials for two agents and each human role."""
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.row_factory = sqlite3.Row

    def insert(table, **fields):
        return conn.execute(
            f"INSERT INTO {table} ({', '.join(fields)}) VALUES ({', '.join('?' * len(fields))})",
            list(fields.values()),
        ).lastrowid

    def rows(sql, *params):
        return [dict(r) for r in conn.execute(sql, params)]

    agent_id = insert(
        "agents", name="tester", display_name="Tester", api_key_hash=hash_api_key(API_KEY)
    )
    other_agent_id = insert(
        "agents", name="other", display_name="Other", api_key_hash=hash_api_key(OTHER_API_KEY)
    )
    project_id = insert("projects", name="Test Project", slug="test-project")

    auth = {
        "agent": {"Authorization": f"Bearer {API_KEY}"},
        "other_agent": {"Authorization": f"Bearer {OTHER_API_KEY}"},
        "anonymous": {},
        "bad_token": {"Authorization": "Bearer not-a-real-token"},
    }
    for role in ("admin", "lead", "viewer"):
        user_id = insert("admin_users", username=f"{role}-user", password_hash="x", role=role)
        token = create_session(user_id, f"{role}-user", role)
        auth[role] = {"Authorization": f"Bearer {token}"}

    yield SimpleNamespace(
        conn=conn, insert=insert, rows=rows, auth=auth,
        agent_id=agent_id, other_agent_id=other_agent_id, project_id=project_id,
    )
    conn.close()

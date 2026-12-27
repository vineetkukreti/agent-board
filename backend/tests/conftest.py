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
from app.middleware.auth import hash_api_key

API_KEY = "test-agent-key"


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = str(tmp_path / "board.db")
    monkeypatch.setattr(database, "DB_PATH", path)
    monkeypatch.setenv("DB_PATH", path)  # the session store reads the env var
    monkeypatch.delenv("GITHUB_WEBHOOK_SECRET", raising=False)
    return path


@pytest.fixture
def client(db_path):
    """API client authenticated as an agent, with server errors as 500s."""
    with TestClient(app, raise_server_exceptions=False) as c:
        c.headers["Authorization"] = f"Bearer {API_KEY}"
        yield c


@pytest.fixture
def board(client, db_path):
    """Direct SQL access, for seeding any state and checking the final rows."""
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    agent_id = conn.execute(
        "INSERT INTO agents (name, display_name, api_key_hash) VALUES ('tester', 'Tester', ?)",
        (hash_api_key(API_KEY),),
    ).lastrowid
    project_id = conn.execute(
        "INSERT INTO projects (name, slug) VALUES ('Test Project', 'test-project')"
    ).lastrowid

    def add_ticket(status="todo", **fields):
        row = {"title": "T", "status": status, "project_id": project_id, **fields}
        return conn.execute(
            f"INSERT INTO tickets ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
            list(row.values()),
        ).lastrowid

    def ticket(ticket_id):
        return dict(conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone())

    def rows(sql, *params):
        return [dict(r) for r in conn.execute(sql, params)]

    yield SimpleNamespace(
        conn=conn, agent_id=agent_id, project_id=project_id,
        add_ticket=add_ticket, ticket=ticket, rows=rows,
    )
    conn.close()

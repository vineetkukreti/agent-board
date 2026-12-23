"""Shared fixtures: every test gets its own throwaway SQLite database."""

from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

from app import database
from app.main import app
from app.middleware.auth import hash_api_key

API_KEY = "test-key-not-a-secret"


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = tmp_path / "board.db"
    # database.py reads DB_PATH at import time, auth.py on every call.
    monkeypatch.setattr(database, "DB_PATH", str(path))
    monkeypatch.setenv("DB_PATH", str(path))
    monkeypatch.delenv("GITHUB_WEBHOOK_SECRET", raising=False)
    return path


@pytest.fixture
def client(db_path):
    with TestClient(app) as c:  # runs lifespan -> init_db
        c.headers["Authorization"] = f"Bearer {API_KEY}"
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO agents (id, name, display_name, api_key_hash) VALUES (9001, 'tester', 'Tester', ?)",
                (hash_api_key(API_KEY),),
            )
            conn.execute("INSERT INTO projects (id, name, slug) VALUES (9001, 'Test Project', 'test-project')")
        yield c


@pytest.fixture
def query(client, db_path):
    """Run SQL directly against the test DB and return rows as dicts."""

    def _query(sql: str, params=()):
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
            conn.commit()
            return rows
        finally:
            conn.close()

    return _query


@pytest.fixture
def make_ticket(query):
    """Insert a ticket directly in any state, bypassing the API under test."""

    def _make(status: str = "todo", sprint_id: int | None = None) -> int:
        return query(
            "INSERT INTO tickets (title, status, project_id, sprint_id) VALUES ('T', ?, 9001, ?) RETURNING id",
            (status, sprint_id),
        )[0]["id"]

    return _make


@pytest.fixture
def get_ticket(query):
    return lambda ticket_id: query("SELECT * FROM tickets WHERE id = ?", (ticket_id,))[0]

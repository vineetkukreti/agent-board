"""
Shared fixtures: every test gets the real FastAPI app on its own throwaway
SQLite file, so tests exercise the actual schema, auth and transactions and
never touch backend/data/agent-board.db.
"""

from __future__ import annotations

import os
import sqlite3
import tempfile

# app.database reads DB_PATH at import time. Point it at a scratch location
# before anything imports the app, so a fixture mistake can't reach real data.
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="agent-board-tests-"), "unused.db")
os.environ["GITHUB_WEBHOOK_SECRET"] = ""

import pytest
from fastapi.testclient import TestClient

from app import database
from app.main import app
from app.middleware.auth import hash_api_key

AGENT_KEY = "test-agent-key"


class Board:
    """Direct SQL access for arranging state and asserting on final rows."""

    def __init__(self, path: str):
        self.path = path

    def execute(self, sql: str, params: tuple = ()) -> int:
        conn = sqlite3.connect(self.path, timeout=5)
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            cursor = conn.execute(sql, params)
            conn.commit()
            return cursor.lastrowid
        finally:
            conn.close()

    def rows(self, sql: str, params: tuple = ()) -> list[dict]:
        conn = sqlite3.connect(self.path, timeout=5)
        try:
            conn.row_factory = sqlite3.Row
            return [dict(r) for r in conn.execute(sql, params)]
        finally:
            conn.close()

    def add_ticket(self, status: str = "todo", **fields) -> int:
        values = {"title": "A ticket", "status": status, "project_id": 1, **fields}
        columns = ", ".join(values)
        marks = ", ".join("?" * len(values))
        return self.execute(
            f"INSERT INTO tickets ({columns}) VALUES ({marks})", tuple(values.values())
        )

    def ticket(self, ticket_id: int) -> dict:
        return self.rows("SELECT * FROM tickets WHERE id = ?", (ticket_id,))[0]

    def events(self, ticket_id: int) -> list[dict]:
        return self.rows(
            "SELECT event_type, old_value, new_value, summary FROM activity_log "
            "WHERE entity_type = 'ticket' AND entity_id = ? ORDER BY id",
            (ticket_id,),
        )


@pytest.fixture
def db_path(tmp_path, monkeypatch) -> str:
    path = str(tmp_path / "board.db")
    monkeypatch.setenv("DB_PATH", path)
    monkeypatch.setattr(database, "DB_PATH", path)
    return path


@pytest.fixture
def client(db_path):
    with TestClient(app, headers={"Authorization": f"Bearer {AGENT_KEY}"}) as c:
        yield c


@pytest.fixture
def board(client, db_path) -> Board:
    """A database holding one agent (id 1, authenticated by `client`) and one project (id 1)."""
    b = Board(db_path)
    b.execute("DELETE FROM agents")
    b.execute("DELETE FROM projects")
    b.execute(
        "INSERT INTO agents (id, name, display_name, api_key_hash) VALUES (1, 'tester', 'Tester', ?)",
        (hash_api_key(AGENT_KEY),),
    )
    b.execute("INSERT INTO projects (id, name, slug) VALUES (1, 'Test', 'test')")
    return b

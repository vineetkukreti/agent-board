"""Shared fixtures: every test gets the real app on its own throwaway SQLite file."""

from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

from app import database
from app.main import app
from app.middleware.auth import hash_api_key

AGENT_KEY = "test-agent-key"


class Board:
    """An authenticated API client plus direct SQL access for asserting final state."""

    def __init__(self, client: TestClient, db_path: str):
        self.client = client
        self.db_path = db_path
        self.project_id = self.sql(
            "INSERT INTO projects (name, slug) VALUES ('Test Project', 'test-project') RETURNING id"
        )[0]["id"]
        self.agent_id = self.sql(
            "INSERT INTO agents (name, display_name, api_key_hash) "
            "VALUES ('test-agent', 'Test Agent', ?) RETURNING id",
            hash_api_key(AGENT_KEY),
        )[0]["id"]

    def sql(self, query: str, *params) -> list[dict]:
        conn = sqlite3.connect(self.db_path, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            rows = [dict(r) for r in conn.execute(query, params).fetchall()]
            conn.commit()
            return rows
        finally:
            conn.close()

    def add_ticket(self, status: str = "todo", **columns) -> int:
        values = {"title": "T", "project_id": self.project_id, "status": status, **columns}
        return self.sql(
            f"INSERT INTO tickets ({', '.join(values)}) "
            f"VALUES ({', '.join('?' * len(values))}) RETURNING id",
            *values.values(),
        )[0]["id"]

    def ticket(self, ticket_id: int) -> dict:
        return self.sql("SELECT * FROM tickets WHERE id = ?", ticket_id)[0]

    def activity(self, ticket_id: int) -> list[dict]:
        return self.sql(
            "SELECT * FROM activity_log WHERE entity_type = 'ticket' AND entity_id = ? ORDER BY id",
            ticket_id,
        )

    def post(self, path: str, json: dict | None = None, **kwargs):
        return self.client.post(f"/api/v1{path}", json=json or {}, **kwargs)

    def put(self, path: str, json: dict):
        return self.client.put(f"/api/v1{path}", json=json)


@pytest.fixture
def board(tmp_path, monkeypatch):
    db_path = str(tmp_path / "board.db")
    # database.py reads DB_PATH at import time; the session store reads it per call.
    monkeypatch.setattr(database, "DB_PATH", db_path)
    monkeypatch.setenv("DB_PATH", db_path)
    monkeypatch.delenv("GITHUB_WEBHOOK_SECRET", raising=False)
    with TestClient(app, headers={"Authorization": f"Bearer {AGENT_KEY}"}) as client:
        yield Board(client, db_path)

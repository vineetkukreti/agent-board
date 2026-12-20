"""Test fixtures: each test gets a fresh, isolated SQLite DB (never the dev DB)."""

import asyncio
import os
import sqlite3

import pytest


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "test.db"
    monkeypatch.setenv("DB_PATH", str(db_file))

    from app import database
    monkeypatch.setattr(database, "DB_PATH", str(db_file))
    asyncio.run(database.init_db())

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.middleware.auth import require_auth
    from app.routes import tickets

    app = FastAPI()
    app.include_router(tickets.router, prefix="/api/v1/tickets")
    app.dependency_overrides[require_auth] = lambda: {"type": "admin"}

    with sqlite3.connect(db_file) as con:
        con.execute("INSERT INTO projects (name, slug) VALUES ('Synthetic', 'synthetic')")

    with TestClient(app) as c:
        c.db_file = db_file
        yield c


@pytest.fixture()
def make_ticket(client):
    def _make(title="Synthetic task"):
        with sqlite3.connect(client.db_file) as con:
            pid = con.execute("SELECT id FROM projects LIMIT 1").fetchone()[0]
        r = client.post("/api/v1/tickets/", json={"title": title, "project_id": pid})
        assert r.status_code == 201, r.text
        return r.json()["id"]
    return _make

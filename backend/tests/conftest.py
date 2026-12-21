"""Test fixtures: isolated temp SQLite DB, auth overridden, no network."""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture()
def client(tmp_path, monkeypatch):
    import app.database as database
    monkeypatch.setattr(database, "DB_PATH", str(tmp_path / "test.db"))

    from fastapi.testclient import TestClient
    from app.main import app
    from app.middleware.auth import require_auth, get_current_admin

    fake = {"admin_id": 1, "username": "test", "role": "admin"}
    app.dependency_overrides[require_auth] = lambda: fake
    app.dependency_overrides[get_current_admin] = lambda: fake
    with TestClient(app) as c:  # runs lifespan -> init_db on temp DB
        yield c
    app.dependency_overrides.clear()


@pytest.fixture()
def db_path(client):
    import app.database as database
    return database._resolved_db_path()


@pytest.fixture()
def make_ticket(client, db_path):
    import sqlite3
    con = sqlite3.connect(db_path)
    con.execute("INSERT OR IGNORE INTO projects (name, slug) VALUES ('synthetic', 'synthetic')")
    con.commit()
    pid = con.execute("SELECT id FROM projects WHERE slug='synthetic'").fetchone()[0]
    con.close()

    def _make(status="todo"):
        r = client.post("/api/v1/tickets/", json={"title": "t", "project_id": pid, "status": status})
        assert r.status_code == 201, r.text
        return r.json()["id"]
    return _make

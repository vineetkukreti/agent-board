"""Shared fixtures: an isolated temp SQLite DB and a TestClient with auth stubbed."""

import os
import sqlite3
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "test.db"
    monkeypatch.setenv("DB_PATH", str(db_file))

    import app.database as database
    monkeypatch.setattr(database, "DB_PATH", str(db_file))

    from fastapi.testclient import TestClient
    from app.main import app
    from app.middleware.auth import require_auth, get_current_admin

    app.dependency_overrides[require_auth] = lambda: {"type": "admin", "id": 1}
    app.dependency_overrides[get_current_admin] = lambda: {"type": "admin", "id": 1}
    with TestClient(app) as c:  # runs lifespan -> init_db on the temp DB
        con = sqlite3.connect(db_file)
        con.execute("INSERT INTO projects (name, slug) VALUES ('synthetic', 'synthetic')")
        con.commit()
        con.close()
        c.db_file = db_file
        yield c
    app.dependency_overrides.clear()

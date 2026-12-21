"""Shared fixtures: isolated temp SQLite DB + tickets router with auth stubbed."""
import asyncio
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "test.db"
    monkeypatch.setenv("DB_PATH", str(db_file))
    from app import database
    monkeypatch.setattr(database, "DB_PATH", str(db_file))
    asyncio.run(database.init_db())

    import sqlite3
    con = sqlite3.connect(db_file)
    con.execute("INSERT INTO projects (name, slug) VALUES ('synthetic', 'synthetic')")
    con.commit()
    con.close()

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.middleware.auth import require_auth
    from app.routes import tickets

    app = FastAPI()
    app.include_router(tickets.router, prefix="/api/v1/tickets")
    app.dependency_overrides[require_auth] = lambda: {"type": "admin"}
    with TestClient(app) as c:
        c.db_file = db_file
        yield c

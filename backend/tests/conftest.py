"""Test fixtures: an isolated temp SQLite DB and the tickets router with auth stubbed."""
import asyncio
import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import database
from app.middleware.auth import require_auth
from app.routes import tickets


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = tmp_path / "test.db"
    monkeypatch.setattr(database, "DB_PATH", str(path))
    asyncio.run(database.init_db())
    with sqlite3.connect(path) as conn:
        conn.execute("INSERT INTO projects (name, slug) VALUES ('synthetic', 'synthetic')")
    return path


@pytest.fixture
def client(db_path):
    app = FastAPI()
    app.include_router(tickets.router, prefix="/api/v1/tickets")
    app.dependency_overrides[require_auth] = lambda: {"role": "admin"}
    with TestClient(app) as c:
        yield c

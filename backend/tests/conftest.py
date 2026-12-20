"""Test fixtures: isolated temp SQLite DB per test, auth bypassed."""
import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture
def client(tmp_path, monkeypatch):
    from app import database
    monkeypatch.setattr(database, "DB_PATH", str(tmp_path / "test.db"))
    asyncio.run(database.init_db())

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.middleware.auth import require_auth
    from app.routes import tickets

    app = FastAPI()
    app.include_router(tickets.router, prefix="/tickets")
    app.dependency_overrides[require_auth] = lambda: {"id": 0, "role": "admin"}

    async def _seed():
        import aiosqlite
        async with aiosqlite.connect(str(database._resolved_db_path())) as db:
            await db.execute("INSERT INTO projects (name, slug) VALUES ('synthetic', 'synthetic')")
            await db.commit()
    asyncio.run(_seed())

    with TestClient(app) as c:
        yield c


@pytest.fixture
def make_ticket(client):
    def _make(status="todo"):
        r = client.post("/tickets/", json={"title": "t", "project_id": 1, "status": status})
        assert r.status_code == 201, r.text
        return r.json()["id"]
    return _make

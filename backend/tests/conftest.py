"""Shared pytest fixtures for Agent Board backend tests."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import httpx
import pytest

from app import database
from app.main import app
from app.middleware.auth import hash_api_key
from app.routes import tracking as tracking_routes
from app.services import sprint_service


TEST_API_KEY = "test-agent-board-api-key"


@pytest.fixture()
def test_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """Create a fresh SQLite database per test with one authenticated agent."""
    db_file = tmp_path / "test-agent-board.db"
    monkeypatch.setenv("DB_PATH", str(db_file))
    monkeypatch.setattr(database, "DB_PATH", str(db_file))

    asyncio.run(database.init_db())

    conn = sqlite3.connect(str(db_file))
    conn.execute(
        """INSERT INTO agents (name, display_name, model, status, api_key_hash)
           VALUES (?, ?, ?, 'active', ?)""",
        ("test-runner", "Test Runner", "claude-sonnet-4-6", hash_api_key(TEST_API_KEY)),
    )
    conn.commit()
    conn.close()

    return {
        "db_path": db_file,
        "headers": {"Authorization": f"Bearer {TEST_API_KEY}"},
    }


@pytest.fixture()
def freeze_utc(monkeypatch: pytest.MonkeyPatch) -> Callable[[datetime], None]:
    """Return a helper that freezes UTC time in sprint_service and tracking routes."""

    def _set(dt: datetime) -> None:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        monkeypatch.setattr(sprint_service, "utc_now", lambda: dt)
        monkeypatch.setattr(tracking_routes, "utc_now", lambda: dt)

    return _set


def make_async_client() -> httpx.AsyncClient:
    """Create an in-process ASGI HTTPX client bound to the FastAPI app."""
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    )

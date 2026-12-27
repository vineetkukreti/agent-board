"""Shared pytest fixtures for Agent Board backend tests."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Iterator

import pytest
from fastapi.testclient import TestClient

import app.database as database
from app.main import app
from app.middleware.auth import create_session, generate_api_key, hash_api_key, hash_password


@pytest.fixture()
def temp_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point database and auth session helpers at an isolated temporary SQLite DB."""
    db_file = tmp_path / "test-agent-board.db"
    monkeypatch.setenv("DB_PATH", str(db_file))
    monkeypatch.setattr(database, "DB_PATH", str(db_file))
    asyncio.run(database.init_db())
    return db_file


@pytest.fixture()
def client(temp_db: Path) -> Iterator[TestClient]:
    """FastAPI TestClient backed by an isolated temporary database."""
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def admin_headers(temp_db: Path) -> dict[str, str]:
    """Create an admin user + session token and return Authorization headers."""
    conn = sqlite3.connect(str(temp_db))
    try:
        cur = conn.execute(
            "INSERT INTO admin_users (username, password_hash, role, display_name) VALUES (?, ?, 'admin', 'Test Admin')",
            ("testadmin", hash_password("secret-pass")),
        )
        admin_id = cur.lastrowid
        conn.commit()
    finally:
        conn.close()
    token = create_session(admin_id, "testadmin", "admin")
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture()
def viewer_headers(temp_db: Path) -> dict[str, str]:
    """Create a viewer user + session token and return Authorization headers."""
    conn = sqlite3.connect(str(temp_db))
    try:
        cur = conn.execute(
            "INSERT INTO admin_users (username, password_hash, role, display_name) VALUES (?, ?, 'viewer', 'Test Viewer')",
            ("testviewer", hash_password("secret-pass")),
        )
        viewer_id = cur.lastrowid
        conn.commit()
    finally:
        conn.close()
    token = create_session(viewer_id, "testviewer", "viewer")
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture()
def agent_headers(temp_db: Path) -> dict[str, str]:
    """Create an agent with an API key and return Authorization headers."""
    raw_key = generate_api_key()
    conn = sqlite3.connect(str(temp_db))
    try:
        conn.execute(
            "INSERT INTO agents (name, display_name, status, api_key_hash) VALUES (?, ?, 'active', ?)",
            ("hook-agent", "Hook Agent", hash_api_key(raw_key)),
        )
        conn.commit()
    finally:
        conn.close()
    return {"Authorization": f"Bearer {raw_key}"}

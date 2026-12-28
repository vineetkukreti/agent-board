"""Shared fixtures: every test runs against its own throwaway SQLite file."""

from __future__ import annotations

import os
import tempfile

# app.database reads DB_PATH at import time. Point it away from the real
# database before anything under app/ is imported; each test then gets its own.
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="agent-board-test-"), "import.db")

import bcrypt
import pytest
from fastapi.testclient import TestClient

from app import database
from app.main import app


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = str(tmp_path / "board.db")
    monkeypatch.setattr(database, "DB_PATH", path)
    monkeypatch.setenv("DB_PATH", path)
    return path


@pytest.fixture(autouse=True)
def fast_password_hashing(monkeypatch):
    """Use bcrypt's lowest cost; the real one takes most of the test time."""
    gensalt = bcrypt.gensalt
    monkeypatch.setattr(bcrypt, "gensalt", lambda: gensalt(rounds=4))


@pytest.fixture
def client(db_path):
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c

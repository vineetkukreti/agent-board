"""Admin logins: expiry, hashed storage, upgrades and password changes."""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import session_store

START = datetime(2026, 6, 1, 12, 0, 0)
SECOND = timedelta(seconds=1)


class Clock:
    def __init__(self):
        self.now = START

    def __call__(self):
        return self.now


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(session_store, "_now", clock)
    monkeypatch.delenv("SESSION_MAX_AGE_DAYS", raising=False)
    monkeypatch.delenv("SESSION_IDLE_DAYS", raising=False)
    return clock


@pytest.fixture
def sql(client, db_path):
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()


@pytest.fixture
def admin(client):
    """Token of the first admin, created through the real setup route."""
    response = client.post("/api/v1/auth/setup", json={"username": "root", "password": "root-pw"})
    assert response.status_code == 201
    return response.json()["token"]


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def me(client, token):
    return client.get("/api/v1/auth/me", headers=bearer(token)).status_code


def login(client, username, password):
    response = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200
    return response.json()["token"]


def add_user(client, admin, username, role="lead"):
    response = client.post(
        "/api/v1/auth/users", headers=bearer(admin),
        json={"username": username, "password": "old-pw", "role": role},
    )
    assert response.status_code == 201
    return response.json()["id"]


# --- limits -----------------------------------------------------------------


def test_login_ends_at_the_idle_limit(client, admin, clock):
    clock.now = START + timedelta(days=30) - SECOND
    assert me(client, admin) == 200  # this use restarts the idle period

    clock.now += timedelta(days=30) - SECOND
    assert me(client, admin) == 200

    clock.now += timedelta(days=30)
    assert me(client, admin) == 401


def test_login_ends_at_the_maximum_age_even_when_used_daily(client, admin, clock):
    for day in range(1, 90):
        clock.now = START + timedelta(days=day)
        assert me(client, admin) == 200

    clock.now = START + timedelta(days=90) - SECOND
    assert me(client, admin) == 200
    clock.now = START + timedelta(days=90)
    assert me(client, admin) == 401


def test_expired_login_is_refused_where_agents_are_also_accepted(client, admin, clock):
    """require_auth has its own code path to the session store."""
    assert client.get("/api/v1/hooks/", headers=bearer(admin)).status_code == 200
    clock.now = START + timedelta(days=30)
    assert client.get("/api/v1/hooks/", headers=bearer(admin)).status_code == 401


def test_limits_come_from_settings_and_zero_switches_them_off(client, admin, clock, monkeypatch):
    clock.now = START + timedelta(hours=12)
    monkeypatch.setenv("SESSION_IDLE_DAYS", "0.5")
    assert me(client, admin) == 401

    monkeypatch.setenv("SESSION_IDLE_DAYS", "0")
    monkeypatch.setenv("SESSION_MAX_AGE_DAYS", "0")
    clock.now = START + timedelta(days=5000)
    assert me(client, admin) == 200


@pytest.mark.parametrize("value", ["-1", "nan", "inf", "30 days", "1e300"])
@pytest.mark.parametrize("setting", ["SESSION_IDLE_DAYS", "SESSION_MAX_AGE_DAYS"])
def test_server_does_not_start_with_an_invalid_limit(db_path, monkeypatch, setting, value):
    monkeypatch.setenv(setting, value)
    with pytest.raises(ValueError, match=setting):
        with TestClient(app):
            pass


# --- clock ------------------------------------------------------------------


def test_login_is_refused_while_the_clock_is_behind_and_works_once_corrected(
    client, admin, clock
):
    clock.now = START - timedelta(minutes=5)  # a small correction is tolerated
    assert me(client, admin) == 200
    clock.now = START - timedelta(minutes=5) - SECOND
    assert me(client, admin) == 401

    with TestClient(app):  # a restart with the wrong clock must not delete it
        pass
    clock.now = START + timedelta(days=1)
    assert me(client, admin) == 200


# --- recording use ----------------------------------------------------------


def test_use_is_written_at_most_once_a_minute(client, admin, clock, sql):
    def last_used():
        return sql.execute("SELECT last_used_at FROM admin_sessions").fetchone()[0]

    clock.now = START + timedelta(seconds=59)
    me(client, admin)
    assert last_used() == "2026-06-01 12:00:00"
    clock.now = START + timedelta(seconds=60)
    me(client, admin)
    assert last_used() == "2026-06-01 12:01:00"


def test_a_locked_database_neither_fails_nor_delays_a_request(client, admin, clock, sql):
    clock.now = START + timedelta(hours=1)
    sql.execute("BEGIN IMMEDIATE")
    started = time.monotonic()
    assert me(client, admin) == 200
    assert time.monotonic() - started < 1.5  # the normal lock timeout is 3 s
    sql.execute("ROLLBACK")

    assert me(client, admin) == 200
    assert sql.execute("SELECT last_used_at FROM admin_sessions").fetchone()[0] == "2026-06-01 13:00:00"


# --- storage and upgrades ---------------------------------------------------


def test_only_the_hash_is_stored_and_the_hash_is_not_a_login(client, admin, sql):
    stored = sql.execute("SELECT token FROM admin_sessions").fetchone()[0]
    assert stored == session_store.hash_token(admin)
    assert me(client, stored) == 401


def test_logout_ends_only_that_login(client, admin):
    other = login(client, "root", "root-pw")
    client.post("/api/v1/auth/logout", headers=bearer(admin))
    assert me(client, admin) == 401
    assert me(client, other) == 200


def test_old_database_is_upgraded_without_logging_people_out(client, admin, sql, clock):
    sql.execute("DROP TABLE admin_sessions")
    sql.execute(  # the table as it was before this change
        "CREATE TABLE admin_sessions (token TEXT PRIMARY KEY, "
        "admin_id INTEGER NOT NULL REFERENCES admin_users(id) ON DELETE CASCADE, "
        "username TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'admin', "
        "created_at TEXT NOT NULL DEFAULT (datetime('now')))"
    )
    for token, created in (("recent-token", "2026-04-20 12:00:00"), ("old-token", "2024-01-01 00:00:00")):
        sql.execute(
            "INSERT INTO admin_sessions (token, admin_id, username, created_at) VALUES (?, 1, 'root', ?)",
            (token, created),
        )

    for _ in range(2):  # the second start must not hash the hashes again
        with TestClient(app):
            pass
        assert me(client, "recent-token") == 200
        assert me(client, "old-token") == 401

    stored = [row[0] for row in sql.execute("SELECT token FROM admin_sessions")]
    assert stored == [session_store.hash_token("recent-token")]

    clock.now = datetime(2026, 4, 20, 12) + timedelta(days=90)  # age counts from the old login
    assert me(client, "recent-token") == 401


@pytest.mark.parametrize("event", ["restart", "login"])
def test_expired_rows_are_deleted(client, admin, sql, clock, event):
    clock.now = START + timedelta(days=30)
    if event == "restart":
        with TestClient(app):
            pass
    else:
        login(client, "root", "root-pw")
    stored = [row[0] for row in sql.execute("SELECT token FROM admin_sessions")]
    assert session_store.hash_token(admin) not in stored
    assert len(stored) == (0 if event == "restart" else 1)


# --- account changes --------------------------------------------------------


def test_changing_your_password_ends_your_other_logins(client, admin):
    copied = login(client, "root", "root-pw")
    add_user(client, admin, "sam")
    sam = login(client, "sam", "old-pw")

    response = client.put("/api/v1/auth/users/1", headers=bearer(admin), json={"password": "new-pw"})
    assert response.status_code == 200
    assert me(client, copied) == 401
    assert me(client, admin) == 200  # the login that made the change
    assert me(client, sam) == 200    # someone else


def test_admin_changing_someones_password_ends_all_their_logins(client, admin):
    user_id = add_user(client, admin, "sam")
    tokens = [login(client, "sam", "old-pw") for _ in range(2)]
    client.put(f"/api/v1/auth/users/{user_id}", headers=bearer(admin), json={"password": "new-pw"})
    assert [me(client, token) for token in tokens] == [401, 401]
    assert me(client, login(client, "sam", "new-pw")) == 200


def test_role_change_applies_at_once_and_does_not_extend_the_login(client, admin, clock):
    user_id = add_user(client, admin, "sam", role="admin")
    sam = login(client, "sam", "old-pw")
    clock.now = START + timedelta(days=29)
    client.put(f"/api/v1/auth/users/{user_id}", headers=bearer(admin), json={"role": "viewer"})
    clock.now = START + timedelta(days=30) - SECOND
    assert client.get("/api/v1/auth/users", headers=bearer(sam)).status_code == 403

    clock.now = START + timedelta(days=90)
    assert me(client, sam) == 401


def test_deleting_a_user_ends_their_logins(client, admin):
    user_id = add_user(client, admin, "sam")
    sam = login(client, "sam", "old-pw")
    client.delete(f"/api/v1/auth/users/{user_id}", headers=bearer(admin))
    assert me(client, sam) == 401

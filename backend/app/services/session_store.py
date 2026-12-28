"""
Admin login sessions, stored in SQLite so they survive a server restart.

- Only the SHA-256 hash of a token is stored, as for agent API keys. Reading
  the database does not give you a working login.
- A session ends at a maximum age, counted from login, or after a period
  without use, whichever comes first. Both limits are settings, in days.
- ``prepare_sessions()`` runs at start-up. It upgrades older databases without
  logging anyone out and deletes expired rows.
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import secrets
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Any

from app import database

logger = logging.getLogger("agent_board.sessions")

MAX_AGE_SETTING = "SESSION_MAX_AGE_DAYS"
IDLE_SETTING = "SESSION_IDLE_DAYS"
DEFAULT_DAYS = {MAX_AGE_SETTING: 90.0, IDLE_SETTING: 30.0}

# Recording every use would add a write to every request.
TOUCH_INTERVAL = timedelta(minutes=1)

# How far ahead of the clock a stored time may be before it is not trusted.
CLOCK_TOLERANCE = timedelta(minutes=5)

_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"  # same as SQLite's datetime('now')


def _now() -> datetime:
    """Current UTC time. Tests replace this to move the clock."""
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def _format(value: datetime) -> str:
    return value.strftime(_TIME_FORMAT)


def _limit(setting: str) -> timedelta | None:
    """Read a limit in days. Returns None when it is switched off with 0.

    Raises ValueError for anything else that is not a positive number, so a
    typo stops the server from starting instead of silently removing the limit.
    """
    raw = os.getenv(setting, "").strip()
    if not raw:
        return timedelta(days=DEFAULT_DAYS[setting])
    try:
        days = float(raw)
        if not math.isfinite(days) or days < 0:
            raise ValueError
        return timedelta(days=days) if days else None
    except (ValueError, OverflowError):
        raise ValueError(
            f"{setting} must be a number of days, or 0 for no limit. Got: {raw!r}"
        ) from None


def _connect() -> sqlite3.Connection:
    db = sqlite3.connect(str(database._resolved_db_path()), timeout=3)
    db.row_factory = sqlite3.Row
    return db


def hash_token(token: str) -> str:
    """Return the form in which a session token is stored."""
    return hashlib.sha256(token.encode()).hexdigest()


def _is_live(created: datetime, last_used: datetime, now: datetime) -> bool:
    # If the clock moved back, stored times lie in the future and the age is
    # unknown. Refuse, but keep the row: it works again once the clock is right.
    if max(created, last_used) > now + CLOCK_TOLERANCE:
        return False
    max_age, idle = _limit(MAX_AGE_SETTING), _limit(IDLE_SETTING)
    if max_age is not None and now - created >= max_age:
        return False
    return idle is None or now - last_used < idle


def _delete_expired(db: sqlite3.Connection, now: datetime) -> int:
    deleted = 0
    for column, setting in (("created_at", MAX_AGE_SETTING), ("last_used_at", IDLE_SETTING)):
        limit = _limit(setting)
        # Compare ages, not dates: now - limit can fall before year 1.
        if limit is not None:
            deleted += db.execute(
                f"DELETE FROM admin_sessions "
                f"WHERE strftime('%s', ?) - strftime('%s', {column}) >= ?",
                (_format(now), limit.total_seconds()),
            ).rowcount
    return deleted


def prepare_sessions() -> None:
    """Check the settings, upgrade old rows and delete expired ones."""
    now = _now()
    with closing(_connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        columns = {row["name"] for row in db.execute("PRAGMA table_info(admin_sessions)")}
        if "last_used_at" not in columns:
            db.execute("ALTER TABLE admin_sessions ADD COLUMN last_used_at TEXT")

        # Only versions that stored the raw token leave last_used_at empty.
        # The last use is unknown, so the idle period starts now; the maximum
        # age still counts from the original login.
        legacy = db.execute(
            "SELECT token FROM admin_sessions WHERE last_used_at IS NULL"
        ).fetchall()
        db.executemany(
            "UPDATE admin_sessions SET token = ?, last_used_at = ? WHERE token = ?",
            [(hash_token(row["token"]), _format(now), row["token"]) for row in legacy],
        )
        deleted = _delete_expired(db, now)
    if legacy or deleted:
        logger.info("Admin sessions: %d upgraded, %d expired and deleted.", len(legacy), deleted)


def create_session(admin_id: int, username: str, role: str = "admin") -> str:
    """Create an admin session and return its token. Only the hash is stored."""
    token = secrets.token_urlsafe(32)
    now = _now()
    with closing(_connect()) as db, db:
        _delete_expired(db, now)
        db.execute(
            "INSERT INTO admin_sessions (token, admin_id, username, role, created_at, last_used_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (hash_token(token), admin_id, username, role, _format(now), _format(now)),
        )
    return token


def get_session(token: str) -> dict[str, Any] | None:
    """Return the session for *token*, or None if it is unknown or has expired."""
    token_hash = hash_token(token)
    now = _now()
    with closing(_connect()) as db:
        row = db.execute(
            "SELECT admin_id, username, role, created_at, last_used_at "
            "FROM admin_sessions WHERE token = ?",
            (token_hash,),
        ).fetchone()
        if row is None or row["last_used_at"] is None:
            return None
        created = datetime.strptime(row["created_at"], _TIME_FORMAT)
        last_used = datetime.strptime(row["last_used_at"], _TIME_FORMAT)
        if not _is_live(created, last_used, now):
            return None
        _touch(db, token_hash, last_used, now)
    return {"admin_id": row["admin_id"], "username": row["username"], "role": row["role"]}


def _touch(db: sqlite3.Connection, token_hash: str, last_used: datetime, now: datetime) -> None:
    """Record that a session was used, at most once per interval."""
    idle = _limit(IDLE_SETTING)
    interval = TOUCH_INTERVAL if idle is None else min(TOUCH_INTERVAL, idle / 10)
    if now - last_used < interval:
        return
    # This runs on the event loop. Waiting for a lock here would also stop the
    # request that holds it, so give up at once; the next request tries again.
    try:
        db.execute("PRAGMA busy_timeout = 0")
        with db:
            db.execute(
                "UPDATE admin_sessions SET last_used_at = ? WHERE token = ?",
                (_format(now), token_hash),
            )
    except sqlite3.OperationalError as exc:
        logger.debug("Could not record session use: %s", exc)


def delete_session(token: str) -> None:
    """Invalidate a session token (logout)."""
    with closing(_connect()) as db, db:
        db.execute("DELETE FROM admin_sessions WHERE token = ?", (hash_token(token),))


def update_sessions_for_user(user_id: int, username: str | None = None, role: str | None = None) -> None:
    """Update active sessions when a user's role or username changes."""
    with closing(_connect()) as db, db:
        if role is not None:
            db.execute("UPDATE admin_sessions SET role = ? WHERE admin_id = ?", (role, user_id))
        if username is not None:
            db.execute("UPDATE admin_sessions SET username = ? WHERE admin_id = ?", (username, user_id))


def delete_sessions_for_user(user_id: int) -> None:
    """Invalidate all sessions for a deleted user."""
    with closing(_connect()) as db, db:
        db.execute("DELETE FROM admin_sessions WHERE admin_id = ?", (user_id,))

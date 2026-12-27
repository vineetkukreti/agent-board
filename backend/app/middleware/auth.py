"""
Agent Board — FastAPI authentication dependencies.

Two auth paths:
  1. Agent auth  — Authorization: Bearer <api_key>
                   Validated by hashing with SHA-256 and looking up
                   agents.api_key_hash in the database.
  2. Admin auth  — Authorization: Bearer <session_token>
                   Validated against the admin_sessions table in SQLite.

Both use the standard Authorization header so a single require_auth
dependency can accept either credential type.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import sqlite3
from pathlib import Path
from typing import Any

import aiosqlite
import bcrypt
from fastapi import Depends, HTTPException, Request, status

from app.database import get_db

# ---------------------------------------------------------------------------
# SQLite-backed session store (survives server restarts)
# ---------------------------------------------------------------------------

def _session_db_path() -> str:
    db_path = os.getenv("DB_PATH", "./data/agent-board.db")
    p = Path(db_path)
    if not p.is_absolute():
        p = (Path(__file__).parent.parent.parent / p).resolve()
    return str(p)

def _session_db() -> sqlite3.Connection:
    db = sqlite3.connect(_session_db_path(), timeout=3)
    db.row_factory = sqlite3.Row
    return db


# ---------------------------------------------------------------------------
# Helpers — hashing & key generation
# ---------------------------------------------------------------------------


def hash_api_key(key: str) -> str:
    """Return the hex-encoded SHA-256 digest of *key*."""
    return hashlib.sha256(key.encode()).hexdigest()


def generate_api_key() -> str:
    """Return a URL-safe random 32-byte API key (43 base64url chars)."""
    return secrets.token_urlsafe(32)


def hash_password(plain: str) -> str:
    """Return a bcrypt hash of *plain* suitable for storing in admin_users."""
    return bcrypt.hashpw(plain.encode(), bcrypt.gensalt()).decode()


def verify_password(plain: str, hashed: str) -> bool:
    """Return True if *plain* matches the stored bcrypt *hashed* password."""
    return bcrypt.checkpw(plain.encode(), hashed.encode())


# ---------------------------------------------------------------------------
# Helpers — session management
# ---------------------------------------------------------------------------


def create_session(admin_id: int, username: str, role: str = "admin") -> str:
    """Create a new admin session token, persist to SQLite, and return the token."""
    token = secrets.token_urlsafe(32)
    db = _session_db()
    try:
        db.execute(
            "INSERT INTO admin_sessions (token, admin_id, username, role) VALUES (?, ?, ?, ?)",
            (token, admin_id, username, role),
        )
        db.commit()
    finally:
        db.close()
    return token


def delete_session(token: str) -> None:
    """Invalidate a session token (logout)."""
    db = _session_db()
    try:
        db.execute("DELETE FROM admin_sessions WHERE token = ?", (token,))
        db.commit()
    finally:
        db.close()


def get_session(token: str) -> dict[str, Any] | None:
    """Look up a session token in SQLite. Returns session dict or None."""
    db = _session_db()
    try:
        row = db.execute(
            "SELECT admin_id, username, role FROM admin_sessions WHERE token = ?",
            (token,),
        ).fetchone()
        if row:
            return {"admin_id": row["admin_id"], "username": row["username"], "role": row["role"]}
        return None
    finally:
        db.close()


def update_sessions_for_user(user_id: int, username: str | None = None, role: str | None = None) -> None:
    """Update active sessions when a user's role or username changes."""
    db = _session_db()
    try:
        if role is not None:
            db.execute("UPDATE admin_sessions SET role = ? WHERE admin_id = ?", (role, user_id))
        if username is not None:
            db.execute("UPDATE admin_sessions SET username = ? WHERE admin_id = ?", (username, user_id))
        db.commit()
    finally:
        db.close()


def delete_sessions_for_user(user_id: int) -> None:
    """Invalidate all sessions for a deleted user."""
    db = _session_db()
    try:
        db.execute("DELETE FROM admin_sessions WHERE admin_id = ?", (user_id,))
        db.commit()
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Internal helper
# ---------------------------------------------------------------------------


def _extract_bearer(request: Request) -> str | None:
    """Pull the raw token/key out of the Authorization header, or return None."""
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return None
    value = auth_header[len("Bearer "):].strip()
    return value if value else None


# ---------------------------------------------------------------------------
# FastAPI auth dependencies
# ---------------------------------------------------------------------------


async def get_current_agent(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
) -> aiosqlite.Row:
    """Validate an agent API key and return the full agents row.

    Reads ``Authorization: Bearer <api_key>``, hashes with SHA-256, and
    looks up the matching row in the agents table.

    Raises:
        401 if the header is missing, malformed, or the key is unknown.
    """
    raw_key = _extract_bearer(request)
    if raw_key is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or malformed Authorization header. Expected: Bearer <api_key>",
            headers={"WWW-Authenticate": "Bearer"},
        )

    key_hash = hash_api_key(raw_key)
    cursor = await db.execute(
        "SELECT * FROM agents WHERE api_key_hash = ? LIMIT 1",
        (key_hash,),
    )
    agent = await cursor.fetchone()
    if agent is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid API key.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return agent


async def get_current_admin(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),  # noqa: ARG001 — kept for DI symmetry
) -> dict[str, Any]:
    """Validate an admin session token and return the session payload dict.

    Reads ``Authorization: Bearer <token>`` and validates against the
    in-memory session store.

    Raises:
        401 if the token is missing or not found in the session store.
    """
    token = _extract_bearer(request)
    if token is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or malformed Authorization header. Expected: Bearer <token>",
            headers={"WWW-Authenticate": "Bearer"},
        )

    session = get_session(token)
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired session token.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return session


async def require_auth(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
) -> aiosqlite.Row | dict[str, Any]:
    """Accept either a valid agent API key or a valid admin session token.

    Tries agent auth first (one DB lookup), then falls back to the
    in-memory session store.  Raises 401 only if both fail.

    Returns:
        An ``aiosqlite.Row`` for agent auth or a session ``dict`` for admin
        auth. Callers that need to distinguish the two can check
        ``isinstance(result, dict)``.
    """
    raw_key = _extract_bearer(request)
    if raw_key is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or malformed Authorization header. Expected: Bearer <key_or_token>",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # 1. Try agent API key (DB lookup)
    key_hash = hash_api_key(raw_key)
    cursor = await db.execute(
        "SELECT * FROM agents WHERE api_key_hash = ? LIMIT 1",
        (key_hash,),
    )
    agent = await cursor.fetchone()
    if agent is not None:
        return agent

    # 2. Try admin session token (SQLite-backed)
    session = get_session(raw_key)
    if session is not None:
        return session

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid credentials — API key or session token not recognised.",
        headers={"WWW-Authenticate": "Bearer"},
    )


# ---------------------------------------------------------------------------
# Role-based access helpers
# ---------------------------------------------------------------------------


def require_role(*allowed_roles: str):
    """Return a dependency that enforces the admin session has one of the
    allowed roles.  Must be used after ``get_current_admin``.

    Usage::

        @router.get("/admin-only", dependencies=[Depends(require_role("admin"))])
        async def admin_only(...): ...
    """

    async def _check(current: dict = Depends(get_current_admin)):
        if current.get("role") not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Requires role: {', '.join(allowed_roles)}. You have: {current.get('role')}",
            )
        return current

    return _check


async def require_admin(current: dict = Depends(get_current_admin)) -> dict:
    """Convenience dependency: admin-only access."""
    if current.get("role") != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required.",
        )
    return current


async def require_write(current: dict = Depends(get_current_admin)) -> dict:
    """Convenience dependency: admin or lead (non-viewer) access."""
    if current.get("role") not in ("admin", "lead"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Write access required. Viewers have read-only access.",
        )
    return current


# ---------------------------------------------------------------------------
# Rules for routes that change data (table: backend/tests/route_access.py)
# ---------------------------------------------------------------------------


async def require_contributor(
    current: aiosqlite.Row | dict[str, Any] = Depends(require_auth),
) -> aiosqlite.Row | dict[str, Any]:
    """Any agent, or a signed-in admin or lead. Viewers are read-only."""
    if isinstance(current, dict) and current.get("role") not in ("admin", "lead"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Write access required. Viewers have read-only access.",
        )
    return current


def require_own_agent_or(*allowed_roles: str):
    """Return a dependency for ``/{agent_id}`` routes: the agent itself, or a
    signed-in user with one of *allowed_roles*. Other agents get a 403.
    """

    async def _check(
        agent_id: int,
        current: aiosqlite.Row | dict[str, Any] = Depends(require_auth),
    ) -> aiosqlite.Row | dict[str, Any]:
        if isinstance(current, dict):
            allowed = current.get("role") in allowed_roles
        else:
            allowed = current["id"] == agent_id
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Only this agent or a user with role {' or '.join(allowed_roles)} may do this.",
            )
        return current

    return _check


def describe_caller(current: aiosqlite.Row | dict[str, Any]) -> str:
    """Name the authenticated caller for the activity log, e.g. "admin 'sam'"."""
    if isinstance(current, dict):
        return f"{current['role']} '{current['username']}'"
    return f"agent '{current['name']}'"


def caller_agent_id(current: aiosqlite.Row | dict[str, Any]) -> int | None:
    """Return the caller's agent id, or None when the caller is a person."""
    return None if isinstance(current, dict) else current["id"]

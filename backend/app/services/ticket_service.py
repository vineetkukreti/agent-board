"""
Agent Board — Ticket status service.

The only place that writes tickets.status after a ticket is created. Routes,
webhooks and session tracking all go through here so the state machine, the
closed_at timestamp and the audit log cannot drift apart between callers.

Nothing here commits. Callers commit once, so a status change lands in the
same transaction as the comment, blocker or field edit that goes with it.
"""

from __future__ import annotations

from typing import Optional

import aiosqlite
from fastapi import HTTPException

from app.services.activity_service import log_activity

TRANSITIONS: dict[str, set[str]] = {
    "todo":        {"in_progress", "cancelled"},
    "in_progress": {"review", "done", "blocked", "todo", "cancelled"},
    "blocked":     {"in_progress", "cancelled"},
    "review":      {"done", "in_progress", "cancelled"},
    "done":        set(),
    "cancelled":   set(),
}
STATUSES = frozenset(TRANSITIONS)
TERMINAL_STATUSES = frozenset(s for s, targets in TRANSITIONS.items() if not targets)


def validate_status(value: str) -> None:
    """Raise 422 unless *value* is a known ticket status."""
    if value not in STATUSES:
        raise HTTPException(
            status_code=422, detail=f"status must be one of {sorted(STATUSES)}"
        )


def validate_transition(current: str, target: str) -> None:
    """Raise 422 unless the state machine allows *current* -> *target*."""
    allowed = TRANSITIONS.get(current, set())
    if target not in allowed:
        raise HTTPException(
            status_code=422,
            detail=f"Cannot transition from '{current}' to '{target}'. "
                   f"Allowed transitions: {sorted(allowed) or 'none'}",
        )


async def _fetch(db: aiosqlite.Connection, ticket_id: int) -> aiosqlite.Row | None:
    cursor = await db.execute(
        "SELECT id, status, project_id, title FROM tickets WHERE id = ?", (ticket_id,)
    )
    return await cursor.fetchone()


async def _write_status(
    db: aiosqlite.Connection,
    ticket: aiosqlite.Row,
    target: str,
    close_summary: Optional[str],
    agent_id: Optional[int],
    log_summary: Optional[str],
) -> None:
    """Move *ticket* to *target*, but only if its status is still the one we read."""
    set_parts = ["status = ?", "updated_at = datetime('now')"]
    values: list = [target]
    if target == "done":
        set_parts.append("closed_at = datetime('now')")
    if close_summary:
        set_parts.append("close_summary = ?")
        values.append(close_summary)

    cursor = await db.execute(
        f"UPDATE tickets SET {', '.join(set_parts)} WHERE id = ? AND status = ?",
        [*values, ticket["id"], ticket["status"]],
    )
    if cursor.rowcount == 0:
        raise HTTPException(
            status_code=409,
            detail=f"Ticket #{ticket['id']} was changed by someone else. "
                   "Reload it and try again.",
        )

    await log_activity(
        db,
        event_type=f"ticket.{target}",
        entity_type="ticket",
        entity_id=ticket["id"],
        agent_id=agent_id,
        project_id=ticket["project_id"],
        old_value=ticket["status"],
        new_value=target,
        summary=log_summary or f"Ticket #{ticket['id']} '{ticket['title']}' moved to {target}",
    )


async def transition_ticket(
    db: aiosqlite.Connection,
    ticket_id: int,
    target: str,
    close_summary: Optional[str] = None,
) -> None:
    """Apply a status change requested by a user or agent.

    Raises:
        404 if the ticket does not exist.
        422 if the state machine forbids the change.
        409 if another writer changed the status after we read it.
    """
    ticket = await _fetch(db, ticket_id)
    if ticket is None:
        raise HTTPException(status_code=404, detail="Ticket not found")
    validate_transition(ticket["status"], target)
    await _write_status(db, ticket, target, close_summary, None, None)


async def close_ticket_from_event(
    db: aiosqlite.Connection,
    ticket_id: int,
    close_summary: Optional[str] = None,
    agent_id: Optional[int] = None,
    log_summary: Optional[str] = None,
) -> bool:
    """Mark a ticket done because an outside event shows the work finished.

    A merged PR or completed session may close a ticket from any open status,
    skipping steps a person would have to take. It never touches a ticket that
    is already done or cancelled.

    Returns:
        True if the ticket was closed, False if it is missing or already closed.
    """
    ticket = await _fetch(db, ticket_id)
    if ticket is None or ticket["status"] in TERMINAL_STATUSES:
        return False
    await _write_status(db, ticket, "done", close_summary, agent_id, log_summary)
    return True

"""
Agent Board — Ticket status service.

The only place that writes tickets.status on an existing ticket. Route
handlers call change_status() for requests made by agents and people, and
close_from_automation() for closes triggered by a finished session or a merged
PR. Neither commits: the caller owns the transaction, so the status, its
activity row and any related writes land together or not at all.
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


def check_status(value: str) -> None:
    """Raise 422 unless *value* is a known ticket status."""
    if value not in TRANSITIONS:
        raise HTTPException(status_code=422, detail=f"status must be one of {sorted(TRANSITIONS)}")


def transition_error(current: str, target: str) -> Optional[str]:
    """Return why current -> target is illegal, or None if it is allowed."""
    allowed = TRANSITIONS.get(current, set())
    if target in allowed:
        return None
    return (
        f"Cannot transition from '{current}' to '{target}'. "
        f"Allowed transitions: {sorted(allowed) or 'none'}"
    )


async def change_status(
    db: aiosqlite.Connection,
    ticket: aiosqlite.Row,
    target: str,
    close_summary: Optional[str] = None,
) -> None:
    """Move *ticket* to *target*, enforcing the transition table.

    *ticket* needs id, status, project_id and title. The write only applies if
    the status is still the one the caller read, so two agents racing on the
    same ticket cannot both succeed.

    Raises:
        422 if the transition is not allowed.
        409 if the status changed since *ticket* was read.
    """
    error = transition_error(ticket["status"], target)
    if error:
        raise HTTPException(status_code=422, detail=error)

    if not await _write_status(db, ticket, target, close_summary):
        raise HTTPException(
            status_code=409,
            detail=f"Ticket #{ticket['id']} is no longer '{ticket['status']}': "
                   "someone else changed it. Reload it and try again.",
        )


async def close_from_automation(
    db: aiosqlite.Connection,
    ticket_id: int,
    close_summary: Optional[str] = None,
    reason: Optional[str] = None,
) -> bool:
    """Mark a ticket done because the work itself finished.

    Automation may skip intermediate states (a PR can merge while its ticket is
    still 'todo'), but it never reopens or rewrites a done or cancelled ticket.
    Returns True if the ticket was closed.
    """
    cursor = await db.execute(
        "SELECT id, status, project_id, title FROM tickets WHERE id = ?", (ticket_id,)
    )
    ticket = await cursor.fetchone()
    if ticket is None or not TRANSITIONS[ticket["status"]]:
        return False
    return await _write_status(db, ticket, "done", close_summary, reason)


async def _write_status(
    db: aiosqlite.Connection,
    ticket: aiosqlite.Row,
    target: str,
    close_summary: Optional[str],
    reason: Optional[str] = None,
) -> bool:
    """Compare-and-swap the status and log it. False if the status had changed."""
    cursor = await db.execute(
        """
        UPDATE tickets
        SET status = ?,
            closed_at = CASE WHEN ? = 'done' THEN datetime('now') ELSE closed_at END,
            close_summary = COALESCE(?, close_summary),
            updated_at = datetime('now')
        WHERE id = ? AND status = ?
        """,
        (target, target, close_summary, ticket["id"], ticket["status"]),
    )
    if cursor.rowcount == 0:
        return False

    summary = f"Ticket #{ticket['id']} '{ticket['title']}' moved to {target}"
    await log_activity(
        db,
        event_type=f"ticket.{target}",
        entity_type="ticket",
        entity_id=ticket["id"],
        agent_id=None,
        project_id=ticket["project_id"],
        old_value=ticket["status"],
        new_value=target,
        summary=f"{summary}: {reason}" if reason else summary,
    )
    return True

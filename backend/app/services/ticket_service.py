"""
Agent Board — Ticket state machine.

This is the only module that may write ``tickets.status`` on an existing
ticket. Every route goes through it so the transition rules, ``closed_at``,
blocker resolution and the audit trail cannot drift apart.

Nothing here commits: callers commit once, so a status change lands in the same
transaction as whatever accompanies it, and a raised error discards both.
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


def is_allowed(current: str, target: str) -> bool:
    return target in TRANSITIONS.get(current, set())


def is_terminal(current: str) -> bool:
    return not TRANSITIONS.get(current)


def require_known_status(value: str) -> None:
    if value not in STATUSES:
        raise HTTPException(422, f"status must be one of {sorted(STATUSES)}")


async def transition_ticket(
    db: aiosqlite.Connection,
    ticket_id: int,
    target: str,
    *,
    agent_id: Optional[int] = None,
    close_summary: Optional[str] = None,
) -> None:
    """Move a ticket to *target* if the state machine allows it.

    Raises 404 for an unknown ticket, 422 for an illegal transition and 409 if
    another writer changed the status after it was read here.
    """
    ticket = await _load(db, ticket_id)
    if ticket is None:
        raise HTTPException(404, "Ticket not found")

    current = ticket["status"]
    if not is_allowed(current, target):
        raise HTTPException(
            422,
            f"Cannot transition from '{current}' to '{target}'. "
            f"Allowed transitions: {sorted(TRANSITIONS.get(current, set())) or 'none'}",
        )
    await _write_status(
        db, ticket, target, agent_id=agent_id, close_summary=close_summary
    )


async def complete_from_automation(
    db: aiosqlite.Connection,
    ticket_id: int,
    *,
    agent_id: Optional[int] = None,
    close_summary: Optional[str] = None,
    summary: Optional[str] = None,
) -> bool:
    """Mark a ticket done because its work finished elsewhere (merged PR, ended session).

    The work is already complete, so this may skip intermediate states, but it
    never touches a done or cancelled ticket. Returns whether the ticket moved.
    """
    ticket = await _load(db, ticket_id)
    if ticket is None or is_terminal(ticket["status"]):
        return False
    await _write_status(
        db, ticket, "done", agent_id=agent_id, close_summary=close_summary, summary=summary
    )
    return True


async def _load(db: aiosqlite.Connection, ticket_id: int):
    cursor = await db.execute(
        "SELECT id, status, project_id, title FROM tickets WHERE id = ?", (ticket_id,)
    )
    return await cursor.fetchone()


async def _write_status(
    db: aiosqlite.Connection,
    ticket,
    target: str,
    *,
    agent_id: Optional[int],
    close_summary: Optional[str],
    summary: Optional[str] = None,
) -> None:
    current = ticket["status"]
    # Matching on the status we read makes this a compare-and-swap: if another
    # writer got in between, no row matches and we must not overwrite theirs.
    cursor = await db.execute(
        """
        UPDATE tickets
        SET status = ?,
            closed_at = CASE WHEN ? = 'done' THEN datetime('now') ELSE closed_at END,
            close_summary = COALESCE(?, close_summary),
            updated_at = datetime('now')
        WHERE id = ? AND status = ?
        """,
        (target, target, close_summary, ticket["id"], current),
    )
    if cursor.rowcount == 0:
        raise HTTPException(
            409,
            f"Ticket #{ticket['id']} is no longer '{current}': it was changed by "
            f"another request. Reload it and try again.",
        )

    if current == "blocked":
        await db.execute(
            "UPDATE blockers SET status = 'resolved', resolved_at = datetime('now') "
            "WHERE ticket_id = ? AND status = 'active'",
            (ticket["id"],),
        )

    await log_activity(
        db,
        event_type=f"ticket.{target}",
        entity_type="ticket",
        entity_id=ticket["id"],
        agent_id=agent_id,
        project_id=ticket["project_id"],
        old_value=current,
        new_value=target,
        summary=summary or f"Ticket #{ticket['id']} '{ticket['title']}' moved to {target}",
    )

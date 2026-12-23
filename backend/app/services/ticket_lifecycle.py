"""
Agent Board — Ticket state machine.

The only place allowed to change `tickets.status`. Every path that moves a
ticket (lifecycle endpoints, PUT, bulk, session end, GitHub webhook) goes
through apply_transition so validation, closed_at, blocker resolution and the
audit entry cannot drift apart. See docs/ticket-lifecycle.md.
"""

from __future__ import annotations

import aiosqlite
from fastapi import HTTPException

from app.services.activity_service import log_activity

TRANSITIONS: dict[str, frozenset[str]] = {
    "todo":        frozenset({"in_progress", "cancelled"}),
    "in_progress": frozenset({"review", "done", "blocked", "todo", "cancelled"}),
    "blocked":     frozenset({"in_progress", "cancelled"}),
    "review":      frozenset({"done", "in_progress", "cancelled"}),
    "done":        frozenset(),
    "cancelled":   frozenset(),
}
STATUSES = frozenset(TRANSITIONS)
TERMINAL = frozenset(s for s, targets in TRANSITIONS.items() if not targets)


def can_transition(current: str, target: str) -> bool:
    return target in TRANSITIONS.get(current, frozenset())


def validate_status(value: str) -> None:
    if value not in STATUSES:
        raise HTTPException(status_code=422, detail=f"status must be one of {sorted(STATUSES)}")


async def apply_transition(
    db: aiosqlite.Connection,
    ticket,
    target: str,
    *,
    close_summary: str | None = None,
    summary: str | None = None,
    merged: bool = False,
) -> None:
    """Move *ticket* to *target* and write the audit entry. Does NOT commit.

    Args:
        ticket:        Row or dict with id, status, title and project_id.
        close_summary: Stored on the ticket when given.
        summary:       Overrides the default activity-log text.
        merged:        A merged PR is external proof of completion, so it may
                       close a ticket from any non-terminal state.

    Raises:
        HTTPException 422 if the transition is illegal, 409 if the ticket
        changed status after *ticket* was read.
    """
    current = ticket["status"]
    allowed = can_transition(current, target) or (
        merged and target == "done" and current not in TERMINAL
    )
    if not allowed:
        raise HTTPException(
            status_code=422,
            detail=f"Ticket #{ticket['id']}: cannot transition from '{current}' to '{target}'. "
                   f"Allowed transitions: {sorted(TRANSITIONS.get(current, ())) or 'none'}",
        )

    # The status guard makes this a compare-and-swap: of two agents claiming
    # the same ticket at once, only one succeeds.
    cursor = await db.execute(
        """
        UPDATE tickets
        SET status = ?,
            closed_at = CASE WHEN ? THEN datetime('now') END,
            close_summary = COALESCE(?, close_summary),
            updated_at = datetime('now')
        WHERE id = ? AND status = ?
        """,
        (target, target in TERMINAL, close_summary, ticket["id"], current),
    )
    if cursor.rowcount == 0:
        raise HTTPException(
            status_code=409,
            detail=f"Ticket #{ticket['id']} is no longer '{current}'; reload and retry",
        )

    if current == "blocked":
        await resolve_blockers(db, ticket["id"])

    await log_activity(
        db,
        event_type=f"ticket.{target}",
        entity_type="ticket",
        entity_id=ticket["id"],
        agent_id=None,
        project_id=ticket["project_id"],
        old_value=current,
        new_value=target,
        summary=summary or f"Ticket #{ticket['id']} '{ticket['title']}' moved to {target}",
    )


async def resolve_blockers(db: aiosqlite.Connection, ticket_id: int) -> None:
    """Resolve every active blocker on a ticket. Does NOT commit."""
    await db.execute(
        "UPDATE blockers SET status = 'resolved', resolved_at = datetime('now') "
        "WHERE ticket_id = ? AND status = 'active'",
        (ticket_id,),
    )

"""
Agent Board — Deletion service.

Deleting a row removes its working data (comments, sessions, tool usage) but
never its activity_log entries, and always adds a "<entity>.deleted" entry
saying which admin did it. Ids are AUTOINCREMENT, so a deleted row's history
can never attach itself to a later row.

Nothing here commits: callers commit once, so a delete and its log entries
land together or not at all.
"""

from __future__ import annotations

from typing import Any

import aiosqlite

from app.services.activity_service import log_activity


def _marks(ids: list[int]) -> str:
    return ",".join("?" * len(ids))


async def log_deletion(
    db: aiosqlite.Connection,
    admin: dict[str, Any],
    entity_type: str,
    entity_id: int,
    name: str | None = None,
    project_id: int | None = None,
) -> None:
    """Record that *admin* deleted a row.

    The activity feed is readable without logging in, so the admin is given by
    id, not username. Pass *name* only if it is already publicly readable.
    """
    label = f"{entity_type.replace('_', ' ').capitalize()} #{entity_id}"
    if name:
        label += f" '{name}'"
    await log_activity(
        db,
        event_type=f"{entity_type}.deleted",
        entity_type=entity_type,
        entity_id=entity_id,
        agent_id=None,
        project_id=project_id,
        old_value=name,
        new_value=None,
        summary=f"{label} deleted by admin #{admin['admin_id']}",
    )


async def delete_tickets(
    db: aiosqlite.Connection, admin: dict[str, Any], ticket_ids: list[int]
) -> int:
    """Delete tickets and their working data. Returns how many existed."""
    cursor = await db.execute(
        f"SELECT id, title, project_id FROM tickets WHERE id IN ({_marks(ticket_ids)}) ORDER BY id",
        ticket_ids,
    )
    tickets = await cursor.fetchall()
    if not tickets:
        return 0

    ids = [t["id"] for t in tickets]
    for table in ("comments", "blockers", "ticket_metrics", "tool_usage_log", "agent_sessions"):
        await db.execute(f"DELETE FROM {table} WHERE ticket_id IN ({_marks(ids)})", ids)
    for t in tickets:
        await log_deletion(db, admin, "ticket", t["id"], t["title"], t["project_id"])
    await db.execute(f"DELETE FROM tickets WHERE id IN ({_marks(ids)})", ids)
    return len(ids)


async def delete_sprints(
    db: aiosqlite.Connection, admin: dict[str, Any], sprint_ids: list[int]
) -> int:
    """Delete sprints only; their remaining tickets go back to the backlog."""
    cursor = await db.execute(
        f"SELECT id, name, project_id FROM sprints WHERE id IN ({_marks(sprint_ids)}) ORDER BY id",
        sprint_ids,
    )
    sprints = await cursor.fetchall()
    for s in sprints:
        await log_deletion(db, admin, "sprint", s["id"], s["name"], s["project_id"])
    await db.execute(f"DELETE FROM sprints WHERE id IN ({_marks(sprint_ids)})", sprint_ids)
    return len(sprints)

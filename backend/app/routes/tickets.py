"""
Agent Board — Ticket routes.

POST /                          — create ticket
GET  /                          — list with filters + pagination
GET  /{id}                      — single ticket with comments and blockers
PUT  /{id}                      — update ticket fields
DELETE /{id}                    — admin only

History:
  GET  /{id}/history            — field-level edit history and diffs

Lifecycle:
  POST /{id}/start
  POST /{id}/block
  POST /{id}/unblock
  POST /{id}/review
  POST /{id}/done

Comments:
  GET  /{id}/comments
  POST /{id}/comments

Blockers:
  GET  /{id}/blockers
  POST /{id}/blockers
  PUT  /{id}/blockers/{bid}/resolve

Bulk:
  POST /bulk/assign
  POST /bulk/status
"""

from __future__ import annotations

import json
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, field_validator

import aiosqlite
from app.database import get_db
from app.middleware.auth import get_current_admin, require_auth
from app.services.activity_service import log_activity
from app.services.ticket_audit import (
    build_history_entry,
    collect_referenced_ids,
    compute_field_changes,
    resolve_actor,
)

router = APIRouter()

# Valid status transitions
_TRANSITIONS: dict[str, set[str]] = {
    "todo":        {"in_progress", "cancelled"},
    "in_progress": {"review", "done", "blocked", "todo", "cancelled"},
    "blocked":     {"in_progress", "cancelled"},
    "review":      {"done", "in_progress", "cancelled"},
    "done":        set(),
    "cancelled":   set(),
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def row_to_dict(row) -> dict:
    return dict(row) if row is not None else {}


def _validate_transition(current: str, target: str) -> None:
    allowed = _TRANSITIONS.get(current, set())
    if target not in allowed:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Cannot transition from '{current}' to '{target}'. "
                   f"Allowed transitions: {sorted(allowed) or 'none'}",
        )


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------


class TicketCreate(BaseModel):
    title: str
    description: Optional[str] = None
    status: Optional[str] = "todo"
    priority: Optional[str] = "p2"
    project_id: int
    assignee_id: Optional[int] = None
    reporter_id: Optional[int] = None
    sprint_id: Optional[int] = None
    parent_id: Optional[int] = None
    tags: Optional[str] = "[]"
    metadata: Optional[str] = "{}"


class TicketUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    status: Optional[str] = None
    priority: Optional[str] = None
    assignee_id: Optional[int] = None
    sprint_id: Optional[int] = None
    parent_id: Optional[int] = None
    tags: Optional[str] = None
    metadata: Optional[str] = None
    close_summary: Optional[str] = None

    @field_validator("assignee_id", "sprint_id", "parent_id", mode="before")
    @classmethod
    def _empty_str_to_none(cls, value: Any) -> Any:
        if isinstance(value, str) and value.strip() == "":
            return None
        return value


class BlockBody(BaseModel):
    reason: str
    blocked_by_ticket_id: Optional[int] = None
    blocked_by_agent_id: Optional[int] = None


class CommentCreate(BaseModel):
    body: str
    author_id: int
    metadata: Optional[str] = "{}"


class BlockerCreate(BaseModel):
    reason: str
    blocked_by_ticket_id: Optional[int] = None
    blocked_by_agent_id: Optional[int] = None


class BulkAssign(BaseModel):
    ticket_ids: list[int]
    assignee_id: Optional[int] = None

    @field_validator("assignee_id", mode="before")
    @classmethod
    def _empty_str_to_none(cls, value: Any) -> Any:
        if isinstance(value, str) and value.strip() == "":
            return None
        return value


class BulkStatus(BaseModel):
    ticket_ids: list[int]
    status: str


# ---------------------------------------------------------------------------
# Routes — Core CRUD
# ---------------------------------------------------------------------------


@router.post("/", status_code=status.HTTP_201_CREATED)
async def create_ticket(
    body: TicketCreate,
    db: aiosqlite.Connection = Depends(get_db),
    _current=Depends(require_auth),
):
    valid_statuses = {"todo", "in_progress", "review", "done", "blocked", "cancelled"}
    valid_priorities = {"p0", "p1", "p2", "p3"}

    if body.status and body.status not in valid_statuses:
        raise HTTPException(status_code=422, detail=f"status must be one of {valid_statuses}")
    if body.priority and body.priority not in valid_priorities:
        raise HTTPException(status_code=422, detail=f"priority must be one of {valid_priorities}")

    # Verify project exists
    cursor = await db.execute("SELECT id FROM projects WHERE id = ?", (body.project_id,))
    if await cursor.fetchone() is None:
        raise HTTPException(status_code=404, detail="Project not found")

    try:
        cursor = await db.execute(
            """
            INSERT INTO tickets
                (title, description, status, priority, project_id, assignee_id,
                 reporter_id, sprint_id, parent_id, tags, metadata)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            RETURNING id, title, description, status, priority, project_id,
                      assignee_id, reporter_id, sprint_id, parent_id,
                      tags, close_summary, closed_at, metadata, created_at, updated_at
            """,
            (
                body.title,
                body.description,
                body.status or "todo",
                body.priority or "p2",
                body.project_id,
                body.assignee_id,
                body.reporter_id,
                body.sprint_id,
                body.parent_id,
                body.tags or "[]",
                body.metadata or "{}",
            ),
        )
        row = await cursor.fetchone()
        actor = resolve_actor(_current)
        await log_activity(
            db,
            event_type="ticket.created",
            entity_type="ticket",
            entity_id=row["id"],
            agent_id=body.reporter_id if body.reporter_id is not None else actor["agent_id"],
            project_id=body.project_id,
            old_value=None,
            new_value=body.title,
            summary=f"Ticket '{body.title}' created in project #{body.project_id}",
            actor_name=actor["name"],
        )
        await db.commit()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    return row_to_dict(row)


@router.get("/")
async def list_tickets(
    project_id: Optional[int] = None,
    ticket_status: Optional[str] = Query(None, alias="status"),
    assignee_id: Optional[int] = None,
    priority: Optional[str] = None,
    sprint_id: Optional[int] = None,
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
    db: aiosqlite.Connection = Depends(get_db),
):
    conditions = []
    params: list = []

    if project_id is not None:
        conditions.append("t.project_id = ?")
        params.append(project_id)
    if ticket_status:
        conditions.append("t.status = ?")
        params.append(ticket_status)
    if assignee_id is not None:
        conditions.append("t.assignee_id = ?")
        params.append(assignee_id)
    if priority:
        conditions.append("t.priority = ?")
        params.append(priority)
    if sprint_id is not None:
        conditions.append("t.sprint_id = ?")
        params.append(sprint_id)

    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""

    count_cursor = await db.execute(
        f"SELECT COUNT(*) as cnt FROM tickets t {where}", params
    )
    total = (await count_cursor.fetchone())["cnt"]

    offset = (page - 1) * per_page
    cursor = await db.execute(
        f"""
        SELECT t.id, t.title, t.description, t.status, t.priority,
               t.project_id, t.assignee_id, t.reporter_id, t.sprint_id,
               t.parent_id, t.tags, t.close_summary, t.closed_at,
               t.metadata, t.created_at, t.updated_at,
               a.display_name as assignee_name,
               p.name as project_name
        FROM tickets t
        LEFT JOIN agents a ON a.id = t.assignee_id
        LEFT JOIN projects p ON p.id = t.project_id
        {where}
        ORDER BY
            CASE t.priority WHEN 'p0' THEN 0 WHEN 'p1' THEN 1 WHEN 'p2' THEN 2 ELSE 3 END,
            t.created_at DESC
        LIMIT ? OFFSET ?
        """,
        [*params, per_page, offset],
    )
    rows = await cursor.fetchall()

    return {
        "data": [row_to_dict(r) for r in rows],
        "pagination": {
            "page": page,
            "per_page": per_page,
            "total": total,
            "pages": max(1, -(-total // per_page)),
        },
    }


@router.get("/{ticket_id}")
async def get_ticket(ticket_id: int, db: aiosqlite.Connection = Depends(get_db)):
    cursor = await db.execute(
        """
        SELECT t.id, t.title, t.description, t.status, t.priority,
               t.project_id, t.assignee_id, t.reporter_id, t.sprint_id,
               t.parent_id, t.tags, t.close_summary, t.closed_at,
               t.metadata, t.created_at, t.updated_at,
               a.display_name as assignee_name,
               r.display_name as reporter_name,
               p.name as project_name
        FROM tickets t
        LEFT JOIN agents a ON a.id = t.assignee_id
        LEFT JOIN agents r ON r.id = t.reporter_id
        LEFT JOIN projects p ON p.id = t.project_id
        WHERE t.id = ?
        """,
        (ticket_id,),
    )
    row = await cursor.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Ticket not found")

    # Comments
    c_cursor = await db.execute(
        """
        SELECT c.id, c.ticket_id, c.author_id, c.body, c.metadata, c.created_at,
               a.display_name as author_name
        FROM comments c
        LEFT JOIN agents a ON a.id = c.author_id
        WHERE c.ticket_id = ?
        ORDER BY c.created_at ASC
        """,
        (ticket_id,),
    )
    comments = [row_to_dict(r) for r in await c_cursor.fetchall()]

    # Blockers
    b_cursor = await db.execute(
        """
        SELECT b.id, b.ticket_id, b.blocked_by_ticket_id, b.blocked_by_agent_id,
               b.reason, b.status, b.resolved_at, b.created_at,
               bt.title as blocked_by_ticket_title,
               ba.display_name as blocked_by_agent_name
        FROM blockers b
        LEFT JOIN tickets bt ON bt.id = b.blocked_by_ticket_id
        LEFT JOIN agents ba ON ba.id = b.blocked_by_agent_id
        WHERE b.ticket_id = ?
        ORDER BY b.created_at DESC
        """,
        (ticket_id,),
    )
    blockers = [row_to_dict(r) for r in await b_cursor.fetchall()]

    ticket = row_to_dict(row)
    ticket["comments"] = comments
    ticket["blockers"] = blockers
    return ticket


@router.put("/{ticket_id}")
async def update_ticket(
    ticket_id: int,
    body: TicketUpdate,
    db: aiosqlite.Connection = Depends(get_db),
    current=Depends(require_auth),
):
    cursor = await db.execute(
        "SELECT id, title, description, status, priority, project_id, assignee_id, "
        "reporter_id, sprint_id, parent_id, tags, close_summary, closed_at, "
        "metadata, created_at, updated_at FROM tickets WHERE id = ?",
        (ticket_id,),
    )
    ticket = await cursor.fetchone()
    if ticket is None:
        raise HTTPException(status_code=404, detail="Ticket not found")

    provided = body.model_fields_set
    if not provided:
        raise HTTPException(status_code=422, detail="No fields to update")

    candidate_updates: dict[str, Any] = {}
    if "title" in provided:
        if body.title is None or not body.title.strip():
            raise HTTPException(status_code=422, detail="title cannot be empty")
        candidate_updates["title"] = body.title
    if "description" in provided:
        candidate_updates["description"] = body.description
    if "status" in provided:
        valid_statuses = {"todo", "in_progress", "review", "done", "blocked", "cancelled"}
        if body.status not in valid_statuses:
            raise HTTPException(status_code=422, detail=f"status must be one of {valid_statuses}")
        candidate_updates["status"] = body.status
    if "priority" in provided:
        valid = {"p0", "p1", "p2", "p3"}
        if body.priority not in valid:
            raise HTTPException(status_code=422, detail=f"priority must be one of {valid}")
        candidate_updates["priority"] = body.priority
    if "assignee_id" in provided:
        if body.assignee_id is not None:
            a_cursor = await db.execute(
                "SELECT id FROM agents WHERE id = ?", (body.assignee_id,)
            )
            if await a_cursor.fetchone() is None:
                raise HTTPException(status_code=404, detail="Assignee agent not found")
        candidate_updates["assignee_id"] = body.assignee_id
    if "sprint_id" in provided:
        if body.sprint_id is not None:
            s_cursor = await db.execute(
                "SELECT id FROM sprints WHERE id = ?", (body.sprint_id,)
            )
            if await s_cursor.fetchone() is None:
                raise HTTPException(status_code=404, detail="Sprint not found")
        candidate_updates["sprint_id"] = body.sprint_id
    if "parent_id" in provided:
        if body.parent_id is not None:
            if body.parent_id == ticket_id:
                raise HTTPException(status_code=422, detail="Ticket cannot be its own parent")
            p_cursor = await db.execute(
                "SELECT id FROM tickets WHERE id = ?", (body.parent_id,)
            )
            if await p_cursor.fetchone() is None:
                raise HTTPException(status_code=404, detail="Parent ticket not found")
        candidate_updates["parent_id"] = body.parent_id
    if "tags" in provided:
        candidate_updates["tags"] = body.tags if body.tags is not None else "[]"
    if "metadata" in provided:
        candidate_updates["metadata"] = body.metadata if body.metadata is not None else "{}"
    if "close_summary" in provided:
        candidate_updates["close_summary"] = body.close_summary

    before = row_to_dict(ticket)
    changed_updates, old_values, new_values = compute_field_changes(before, candidate_updates)

    if changed_updates:
        set_parts = [f"{k} = ?" for k in changed_updates] + ["updated_at = datetime('now')"]
        set_clause = ", ".join(set_parts)
        values = list(changed_updates.values()) + [ticket_id]

        actor = resolve_actor(current)
        changed_list = ", ".join(changed_updates.keys())

        await db.execute(f"UPDATE tickets SET {set_clause} WHERE id = ?", values)
        await log_activity(
            db,
            event_type="ticket.updated",
            entity_type="ticket",
            entity_id=ticket_id,
            agent_id=actor["agent_id"],
            project_id=ticket["project_id"],
            old_value=json.dumps(old_values),
            new_value=json.dumps(new_values),
            summary=f"Ticket #{ticket_id} updated by {actor['name']}: {changed_list}",
            actor_name=actor["name"],
        )
        await db.commit()

    cursor = await db.execute(
        "SELECT id, title, description, status, priority, project_id, assignee_id, "
        "reporter_id, sprint_id, parent_id, tags, close_summary, closed_at, "
        "metadata, created_at, updated_at FROM tickets WHERE id = ?",
        (ticket_id,),
    )
    return row_to_dict(await cursor.fetchone())


@router.get("/{ticket_id}/history")
async def get_ticket_history(
    ticket_id: int,
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
    db: aiosqlite.Connection = Depends(get_db),
):
    cursor = await db.execute("SELECT id FROM tickets WHERE id = ?", (ticket_id,))
    if await cursor.fetchone() is None:
        raise HTTPException(status_code=404, detail="Ticket not found")

    count_cursor = await db.execute(
        "SELECT COUNT(*) as cnt FROM activity_log "
        "WHERE entity_type = 'ticket' AND entity_id = ?",
        (ticket_id,),
    )
    total = (await count_cursor.fetchone())["cnt"]

    offset = (page - 1) * per_page
    cursor = await db.execute(
        """
        SELECT al.id, al.event_type, al.entity_type, al.entity_id,
               al.agent_id, al.actor_name, al.project_id,
               al.old_value, al.new_value, al.summary, al.created_at,
               a.display_name as agent_name
        FROM activity_log al
        LEFT JOIN agents a ON a.id = al.agent_id
        WHERE al.entity_type = 'ticket' AND al.entity_id = ?
        ORDER BY al.created_at DESC, al.id DESC
        LIMIT ? OFFSET ?
        """,
        (ticket_id, per_page, offset),
    )
    rows = [row_to_dict(r) for r in await cursor.fetchall()]

    agent_ids, sprint_ids = collect_referenced_ids(rows)
    agent_names: dict[int, str] = {}
    if agent_ids:
        placeholders = ",".join("?" * len(agent_ids))
        a_cursor = await db.execute(
            f"SELECT id, display_name, name FROM agents WHERE id IN ({placeholders})",
            list(agent_ids),
        )
        for a in await a_cursor.fetchall():
            agent_names[a["id"]] = a["display_name"] or a["name"]

    sprint_names: dict[int, str] = {}
    if sprint_ids:
        placeholders = ",".join("?" * len(sprint_ids))
        s_cursor = await db.execute(
            f"SELECT id, name FROM sprints WHERE id IN ({placeholders})",
            list(sprint_ids),
        )
        for s in await s_cursor.fetchall():
            sprint_names[s["id"]] = s["name"]

    history = [build_history_entry(r, agent_names, sprint_names) for r in rows]

    return {
        "ticket_id": ticket_id,
        "data": history,
        "pagination": {
            "page": page,
            "per_page": per_page,
            "total": total,
            "pages": max(1, -(-total // per_page)),
        },
    }


@router.delete("/{ticket_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_ticket(
    ticket_id: int,
    db: aiosqlite.Connection = Depends(get_db),
    _current: dict = Depends(get_current_admin),
):
    cursor = await db.execute("SELECT id FROM tickets WHERE id = ?", (ticket_id,))
    if await cursor.fetchone() is None:
        raise HTTPException(status_code=404, detail="Ticket not found")

    # Cascade delete children
    await db.execute("DELETE FROM comments WHERE ticket_id = ?", (ticket_id,))
    await db.execute("DELETE FROM blockers WHERE ticket_id = ?", (ticket_id,))
    await db.execute("DELETE FROM ticket_metrics WHERE ticket_id = ?", (ticket_id,))
    await db.execute("DELETE FROM tool_usage_log WHERE ticket_id = ?", (ticket_id,))
    await db.execute("DELETE FROM agent_sessions WHERE ticket_id = ?", (ticket_id,))
    await db.execute("DELETE FROM activity_log WHERE entity_type = 'ticket' AND entity_id = ?", (ticket_id,))
    await db.execute("DELETE FROM tickets WHERE id = ?", (ticket_id,))
    await db.commit()


# ---------------------------------------------------------------------------
# Lifecycle transitions
# ---------------------------------------------------------------------------


async def _transition(
    ticket_id: int,
    target_status: str,
    db: aiosqlite.Connection,
    extra_fields: Optional[dict] = None,
    agent_id: Optional[int] = None,
    actor_name: Optional[str] = None,
) -> dict:
    cursor = await db.execute(
        "SELECT id, status, project_id, title FROM tickets WHERE id = ?",
        (ticket_id,),
    )
    ticket = await cursor.fetchone()
    if ticket is None:
        raise HTTPException(status_code=404, detail="Ticket not found")

    _validate_transition(ticket["status"], target_status)

    set_parts = ["status = ?", "updated_at = datetime('now')"]
    values: list = [target_status]

    if extra_fields:
        for k, v in extra_fields.items():
            set_parts.append(f"{k} = ?")
            values.append(v)

    values.append(ticket_id)
    await db.execute(
        f"UPDATE tickets SET {', '.join(set_parts)} WHERE id = ?", values
    )
    await log_activity(
        db,
        event_type=f"ticket.{target_status}",
        entity_type="ticket",
        entity_id=ticket_id,
        agent_id=agent_id,
        project_id=ticket["project_id"],
        old_value=ticket["status"],
        new_value=target_status,
        summary=f"Ticket #{ticket_id} '{ticket['title']}' moved to {target_status}",
        actor_name=actor_name,
    )
    await db.commit()

    cursor = await db.execute(
        "SELECT id, title, status, priority, project_id, assignee_id, "
        "close_summary, closed_at, updated_at FROM tickets WHERE id = ?",
        (ticket_id,),
    )
    return row_to_dict(await cursor.fetchone())


@router.post("/{ticket_id}/start")
async def start_ticket(
    ticket_id: int,
    db: aiosqlite.Connection = Depends(get_db),
    current=Depends(require_auth),
):
    actor = resolve_actor(current)
    return await _transition(
        ticket_id, "in_progress", db, agent_id=actor["agent_id"], actor_name=actor["name"]
    )


@router.post("/{ticket_id}/block")
async def block_ticket(
    ticket_id: int,
    body: BlockBody,
    db: aiosqlite.Connection = Depends(get_db),
    current=Depends(require_auth),
):
    actor = resolve_actor(current)
    result = await _transition(
        ticket_id, "blocked", db, agent_id=actor["agent_id"], actor_name=actor["name"]
    )

    # Insert blocker record
    await db.execute(
        """
        INSERT INTO blockers (ticket_id, blocked_by_ticket_id, blocked_by_agent_id, reason)
        VALUES (?, ?, ?, ?)
        """,
        (ticket_id, body.blocked_by_ticket_id, body.blocked_by_agent_id, body.reason),
    )
    await db.commit()
    return result


@router.post("/{ticket_id}/unblock")
async def unblock_ticket(
    ticket_id: int,
    db: aiosqlite.Connection = Depends(get_db),
    current=Depends(require_auth),
):
    actor = resolve_actor(current)
    # Resolve all active blockers for this ticket
    await db.execute(
        "UPDATE blockers SET status = 'resolved', resolved_at = datetime('now') "
        "WHERE ticket_id = ? AND status = 'active'",
        (ticket_id,),
    )
    return await _transition(
        ticket_id, "in_progress", db, agent_id=actor["agent_id"], actor_name=actor["name"]
    )


@router.post("/{ticket_id}/review")
async def review_ticket(
    ticket_id: int,
    db: aiosqlite.Connection = Depends(get_db),
    current=Depends(require_auth),
):
    actor = resolve_actor(current)
    return await _transition(
        ticket_id, "review", db, agent_id=actor["agent_id"], actor_name=actor["name"]
    )


@router.post("/{ticket_id}/done")
async def done_ticket(
    ticket_id: int,
    close_summary: Optional[str] = None,
    db: aiosqlite.Connection = Depends(get_db),
    current=Depends(require_auth),
):
    actor = resolve_actor(current)
    extra: dict = {"closed_at": "datetime('now')"}
    if close_summary:
        extra["close_summary"] = close_summary
    return await _transition(
        ticket_id,
        "done",
        db,
        extra_fields=extra,
        agent_id=actor["agent_id"],
        actor_name=actor["name"],
    )


# ---------------------------------------------------------------------------
# Comments
# ---------------------------------------------------------------------------


@router.get("/{ticket_id}/comments")
async def list_comments(ticket_id: int, db: aiosqlite.Connection = Depends(get_db)):
    cursor = await db.execute("SELECT id FROM tickets WHERE id = ?", (ticket_id,))
    if await cursor.fetchone() is None:
        raise HTTPException(status_code=404, detail="Ticket not found")

    cursor = await db.execute(
        """
        SELECT c.id, c.ticket_id, c.author_id, c.body, c.metadata, c.created_at,
               a.display_name as author_name
        FROM comments c
        LEFT JOIN agents a ON a.id = c.author_id
        WHERE c.ticket_id = ?
        ORDER BY c.created_at ASC
        """,
        (ticket_id,),
    )
    rows = await cursor.fetchall()
    return {"data": [row_to_dict(r) for r in rows]}


@router.post("/{ticket_id}/comments", status_code=status.HTTP_201_CREATED)
async def add_comment(
    ticket_id: int,
    body: CommentCreate,
    db: aiosqlite.Connection = Depends(get_db),
    _current=Depends(require_auth),
):
    cursor = await db.execute(
        "SELECT id, project_id FROM tickets WHERE id = ?", (ticket_id,)
    )
    ticket = await cursor.fetchone()
    if ticket is None:
        raise HTTPException(status_code=404, detail="Ticket not found")

    cursor = await db.execute(
        """
        INSERT INTO comments (ticket_id, author_id, body, metadata)
        VALUES (?, ?, ?, ?)
        RETURNING id, ticket_id, author_id, body, metadata, created_at
        """,
        (ticket_id, body.author_id, body.body, body.metadata or "{}"),
    )
    row = await cursor.fetchone()
    await log_activity(
        db,
        event_type="ticket.commented",
        entity_type="ticket",
        entity_id=ticket_id,
        agent_id=body.author_id,
        project_id=ticket["project_id"],
        old_value=None,
        new_value=None,
        summary=f"Comment added to ticket #{ticket_id}",
    )
    await db.commit()
    return row_to_dict(row)


# ---------------------------------------------------------------------------
# Blockers
# ---------------------------------------------------------------------------


@router.get("/{ticket_id}/blockers")
async def list_blockers(ticket_id: int, db: aiosqlite.Connection = Depends(get_db)):
    cursor = await db.execute("SELECT id FROM tickets WHERE id = ?", (ticket_id,))
    if await cursor.fetchone() is None:
        raise HTTPException(status_code=404, detail="Ticket not found")

    cursor = await db.execute(
        """
        SELECT b.id, b.ticket_id, b.blocked_by_ticket_id, b.blocked_by_agent_id,
               b.reason, b.status, b.resolved_at, b.created_at,
               bt.title as blocked_by_ticket_title,
               ba.display_name as blocked_by_agent_name
        FROM blockers b
        LEFT JOIN tickets bt ON bt.id = b.blocked_by_ticket_id
        LEFT JOIN agents ba ON ba.id = b.blocked_by_agent_id
        WHERE b.ticket_id = ?
        ORDER BY b.created_at DESC
        """,
        (ticket_id,),
    )
    rows = await cursor.fetchall()
    return {"data": [row_to_dict(r) for r in rows]}


@router.post("/{ticket_id}/blockers", status_code=status.HTTP_201_CREATED)
async def add_blocker(
    ticket_id: int,
    body: BlockerCreate,
    db: aiosqlite.Connection = Depends(get_db),
    _current=Depends(require_auth),
):
    cursor = await db.execute(
        "SELECT id, project_id FROM tickets WHERE id = ?", (ticket_id,)
    )
    ticket = await cursor.fetchone()
    if ticket is None:
        raise HTTPException(status_code=404, detail="Ticket not found")

    cursor = await db.execute(
        """
        INSERT INTO blockers (ticket_id, blocked_by_ticket_id, blocked_by_agent_id, reason)
        VALUES (?, ?, ?, ?)
        RETURNING id, ticket_id, blocked_by_ticket_id, blocked_by_agent_id,
                  reason, status, resolved_at, created_at
        """,
        (ticket_id, body.blocked_by_ticket_id, body.blocked_by_agent_id, body.reason),
    )
    row = await cursor.fetchone()
    await log_activity(
        db,
        event_type="ticket.blocker_added",
        entity_type="ticket",
        entity_id=ticket_id,
        agent_id=None,
        project_id=ticket["project_id"],
        old_value=None,
        new_value=body.reason,
        summary=f"Blocker added to ticket #{ticket_id}: {body.reason}",
    )
    await db.commit()
    return row_to_dict(row)


@router.put("/{ticket_id}/blockers/{blocker_id}/resolve")
async def resolve_blocker(
    ticket_id: int,
    blocker_id: int,
    db: aiosqlite.Connection = Depends(get_db),
    _current=Depends(require_auth),
):
    cursor = await db.execute(
        "SELECT id, project_id FROM tickets WHERE id = ?", (ticket_id,)
    )
    ticket = await cursor.fetchone()
    if ticket is None:
        raise HTTPException(status_code=404, detail="Ticket not found")

    cursor = await db.execute(
        "SELECT id, status FROM blockers WHERE id = ? AND ticket_id = ?",
        (blocker_id, ticket_id),
    )
    blocker = await cursor.fetchone()
    if blocker is None:
        raise HTTPException(status_code=404, detail="Blocker not found")

    if blocker["status"] == "resolved":
        raise HTTPException(status_code=422, detail="Blocker is already resolved")

    await db.execute(
        "UPDATE blockers SET status = 'resolved', resolved_at = datetime('now') WHERE id = ?",
        (blocker_id,),
    )
    await log_activity(
        db,
        event_type="ticket.blocker_resolved",
        entity_type="ticket",
        entity_id=ticket_id,
        agent_id=None,
        project_id=ticket["project_id"],
        old_value="active",
        new_value="resolved",
        summary=f"Blocker #{blocker_id} resolved on ticket #{ticket_id}",
    )
    await db.commit()

    cursor = await db.execute(
        "SELECT id, ticket_id, reason, status, resolved_at, created_at FROM blockers WHERE id = ?",
        (blocker_id,),
    )
    return row_to_dict(await cursor.fetchone())


# ---------------------------------------------------------------------------
# Bulk operations
# ---------------------------------------------------------------------------


@router.post("/bulk/assign")
async def bulk_assign(
    body: BulkAssign,
    db: aiosqlite.Connection = Depends(get_db),
    current=Depends(require_auth),
):
    if not body.ticket_ids:
        raise HTTPException(status_code=422, detail="ticket_ids cannot be empty")

    # Verify assignee exists when assigning (None unassigns)
    if body.assignee_id is not None:
        cursor = await db.execute(
            "SELECT id FROM agents WHERE id = ?", (body.assignee_id,)
        )
        if await cursor.fetchone() is None:
            raise HTTPException(status_code=404, detail="Assignee agent not found")

    placeholders = ",".join("?" * len(body.ticket_ids))
    existing_cursor = await db.execute(
        f"SELECT id, project_id, assignee_id FROM tickets WHERE id IN ({placeholders})",
        body.ticket_ids,
    )
    existing_tickets = await existing_cursor.fetchall()

    await db.execute(
        f"UPDATE tickets SET assignee_id = ?, updated_at = datetime('now') "
        f"WHERE id IN ({placeholders})",
        [body.assignee_id, *body.ticket_ids],
    )

    actor = resolve_actor(current)
    for t in existing_tickets:
        if t["assignee_id"] != body.assignee_id:
            await log_activity(
                db,
                event_type="ticket.updated",
                entity_type="ticket",
                entity_id=t["id"],
                agent_id=actor["agent_id"],
                project_id=t["project_id"],
                old_value=json.dumps({"assignee_id": t["assignee_id"]}),
                new_value=json.dumps({"assignee_id": body.assignee_id}),
                summary=f"Ticket #{t['id']} updated by {actor['name']}: assignee_id",
                actor_name=actor["name"],
            )

    await db.commit()

    return {"updated": len(existing_tickets), "assignee_id": body.assignee_id}


@router.post("/bulk/status")
async def bulk_status(
    body: BulkStatus,
    db: aiosqlite.Connection = Depends(get_db),
    _current=Depends(require_auth),
):
    if not body.ticket_ids:
        raise HTTPException(status_code=422, detail="ticket_ids cannot be empty")

    valid = {"todo", "in_progress", "review", "done", "blocked", "cancelled"}
    if body.status not in valid:
        raise HTTPException(status_code=422, detail=f"status must be one of {valid}")

    placeholders = ",".join("?" * len(body.ticket_ids))
    await db.execute(
        f"UPDATE tickets SET status = ?, updated_at = datetime('now') "
        f"WHERE id IN ({placeholders})",
        [body.status, *body.ticket_ids],
    )
    await db.commit()

    return {"updated": len(body.ticket_ids), "status": body.status}


class BulkDelete(BaseModel):
    ticket_ids: list[int]


@router.post("/bulk/delete")
async def bulk_delete(
    body: BulkDelete,
    db: aiosqlite.Connection = Depends(get_db),
    _current=Depends(require_auth),
):
    if not body.ticket_ids:
        raise HTTPException(status_code=422, detail="ticket_ids cannot be empty")

    placeholders = ",".join("?" * len(body.ticket_ids))

    # Cascade: delete children first
    await db.execute(f"DELETE FROM comments WHERE ticket_id IN ({placeholders})", body.ticket_ids)
    await db.execute(f"DELETE FROM blockers WHERE ticket_id IN ({placeholders})", body.ticket_ids)
    await db.execute(f"DELETE FROM ticket_metrics WHERE ticket_id IN ({placeholders})", body.ticket_ids)
    await db.execute(f"DELETE FROM tool_usage_log WHERE ticket_id IN ({placeholders})", body.ticket_ids)
    await db.execute(f"DELETE FROM agent_sessions WHERE ticket_id IN ({placeholders})", body.ticket_ids)
    await db.execute(
        f"DELETE FROM activity_log WHERE entity_type = 'ticket' AND entity_id IN ({placeholders})",
        body.ticket_ids,
    )
    await db.execute(
        f"DELETE FROM tickets WHERE id IN ({placeholders})",
        body.ticket_ids,
    )
    await db.commit()

    return {"deleted": len(body.ticket_ids)}

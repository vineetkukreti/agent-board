"""
Agent Board — Project routes.

Full CRUD + stats + mix-up detection & split endpoints.

GET    /           — list all projects (optional ?cwd= filter by canonical root)
POST   /           — create project
GET    /mixups     — list projects whose sessions span multiple canonical roots
GET    /{id}       — single project
PUT    /{id}       — update project
DELETE /{id}       — delete project (admin only)
GET    /{id}/stats — ticket counts by status for this project
POST   /{id}/split — split sessions/tickets for one root out of a mixed project
"""

from __future__ import annotations

import json
import sqlite3
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel

import aiosqlite
from app.database import get_db
from app.middleware.auth import get_current_admin, require_auth, require_write
from app.services.activity_service import log_activity
from app.services.project_identity import (
    _is_subpath,
    choose_unique_label,
    detect_project_mixups,
    find_project_by_cwd,
    resolve_project_root,
)

router = APIRouter()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def row_to_dict(row) -> dict:
    return dict(row) if row is not None else {}


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------


class ProjectCreate(BaseModel):
    name: str
    slug: str
    root_path: Optional[str] = None
    description: Optional[str] = None
    status: Optional[str] = "active"
    metadata: Optional[str] = "{}"


class ProjectUpdate(BaseModel):
    name: Optional[str] = None
    slug: Optional[str] = None
    root_path: Optional[str] = None
    description: Optional[str] = None
    status: Optional[str] = None
    metadata: Optional[str] = None


class ProjectSplitRequest(BaseModel):
    root_path: str
    target_project_id: Optional[int] = None
    name: Optional[str] = None
    slug: Optional[str] = None


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.get("/")
async def list_projects(
    cwd: Optional[str] = Query(default=None, description="Filter by canonical project root for this directory"),
    db: aiosqlite.Connection = Depends(get_db),
):
    if cwd:
        matched = await find_project_by_cwd(db, cwd)
        if not matched:
            return {"data": []}
        cursor = await db.execute(
            """
            SELECT p.id, p.name, p.slug, p.root_path, p.description, p.status,
                   p.metadata, p.created_at, p.updated_at,
                   COUNT(t.id) as ticket_count
            FROM projects p
            LEFT JOIN tickets t ON t.project_id = p.id
            WHERE p.id = ?
            GROUP BY p.id
            """,
            (matched["id"],),
        )
        row = await cursor.fetchone()
        return {"data": [row_to_dict(row)] if row else []}

    cursor = await db.execute(
        """
        SELECT p.id, p.name, p.slug, p.root_path, p.description, p.status,
               p.metadata, p.created_at, p.updated_at,
               COUNT(t.id) as ticket_count
        FROM projects p
        LEFT JOIN tickets t ON t.project_id = p.id
        GROUP BY p.id
        ORDER BY p.created_at DESC
        """
    )
    rows = await cursor.fetchall()
    return {"data": [row_to_dict(r) for r in rows]}


@router.post("/", status_code=status.HTTP_201_CREATED)
async def create_project(
    body: ProjectCreate,
    db: aiosqlite.Connection = Depends(get_db),
    _current=Depends(require_auth),
):
    valid_statuses = {"active", "archived", "paused"}
    if body.status and body.status not in valid_statuses:
        raise HTTPException(status_code=422, detail=f"status must be one of {valid_statuses}")

    canonical_root = None
    if body.root_path and body.root_path.strip():
        canonical_root, _ = resolve_project_root(body.root_path)

    try:
        cursor = await db.execute(
            """
            INSERT INTO projects (name, slug, root_path, description, status, metadata)
            VALUES (?, ?, ?, ?, ?, ?)
            RETURNING id, name, slug, root_path, description, status, metadata, created_at, updated_at
            """,
            (
                body.name,
                body.slug,
                canonical_root,
                body.description,
                body.status or "active",
                body.metadata or "{}",
            ),
        )
        row = await cursor.fetchone()
        await log_activity(
            db,
            event_type="project.created",
            entity_type="project",
            entity_id=row["id"],
            agent_id=None,
            project_id=row["id"],
            old_value=None,
            new_value=body.name,
            summary=f"Project '{body.name}' created",
        )
        await db.commit()
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))

    return row_to_dict(row)


@router.get("/mixups")
async def list_project_mixups(
    db: aiosqlite.Connection = Depends(get_db),
    _current=Depends(require_auth),
):
    """List projects whose recorded sessions span multiple distinct canonical roots."""
    mixups = await detect_project_mixups(db)
    return {"count": len(mixups), "data": mixups}


@router.get("/{project_id}")
async def get_project(project_id: int, db: aiosqlite.Connection = Depends(get_db)):
    cursor = await db.execute(
        """
        SELECT p.id, p.name, p.slug, p.root_path, p.description, p.status,
               p.metadata, p.created_at, p.updated_at,
               COUNT(t.id) as ticket_count
        FROM projects p
        LEFT JOIN tickets t ON t.project_id = p.id
        WHERE p.id = ?
        GROUP BY p.id
        """,
        (project_id,),
    )
    row = await cursor.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Project not found")
    return row_to_dict(row)


@router.put("/{project_id}")
async def update_project(
    project_id: int,
    body: ProjectUpdate,
    db: aiosqlite.Connection = Depends(get_db),
    _current=Depends(require_auth),
):
    cursor = await db.execute("SELECT id FROM projects WHERE id = ?", (project_id,))
    if await cursor.fetchone() is None:
        raise HTTPException(status_code=404, detail="Project not found")

    valid_statuses = {"active", "archived", "paused"}
    if body.status and body.status not in valid_statuses:
        raise HTTPException(status_code=422, detail=f"status must be one of {valid_statuses}")

    updates: dict = {}
    if body.name is not None:
        updates["name"] = body.name
    if body.slug is not None:
        updates["slug"] = body.slug
    if body.root_path is not None:
        if body.root_path.strip():
            canonical_root, _ = resolve_project_root(body.root_path)
            updates["root_path"] = canonical_root
        else:
            updates["root_path"] = None
    if body.description is not None:
        updates["description"] = body.description
    if body.status is not None:
        updates["status"] = body.status
    if body.metadata is not None:
        updates["metadata"] = body.metadata

    if not updates:
        raise HTTPException(status_code=422, detail="No fields to update")

    set_parts = [f"{k} = ?" for k in updates] + ["updated_at = datetime('now')"]
    set_clause = ", ".join(set_parts)
    values = list(updates.values()) + [project_id]

    try:
        await db.execute(f"UPDATE projects SET {set_clause} WHERE id = ?", values)
        await log_activity(
            db,
            event_type="project.updated",
            entity_type="project",
            entity_id=project_id,
            agent_id=None,
            project_id=project_id,
            old_value=None,
            new_value=str(updates),
            summary=f"Project #{project_id} updated",
        )
        await db.commit()
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))

    cursor = await db.execute(
        "SELECT id, name, slug, root_path, description, status, metadata, created_at, updated_at "
        "FROM projects WHERE id = ?",
        (project_id,),
    )
    return row_to_dict(await cursor.fetchone())


@router.delete("/{project_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_project(
    project_id: int,
    db: aiosqlite.Connection = Depends(get_db),
    _current: dict = Depends(get_current_admin),
):
    cursor = await db.execute("SELECT id FROM projects WHERE id = ?", (project_id,))
    if await cursor.fetchone() is None:
        raise HTTPException(status_code=404, detail="Project not found")

    await _cascade_delete_project(db, project_id)
    await db.commit()


class BulkDeleteRequest(BaseModel):
    ids: list[int]


@router.post("/bulk/delete", status_code=status.HTTP_204_NO_CONTENT)
async def bulk_delete_projects(
    body: BulkDeleteRequest,
    db: aiosqlite.Connection = Depends(get_db),
    _current: dict = Depends(get_current_admin),
):
    if not body.ids:
        raise HTTPException(status_code=422, detail="ids list must not be empty")

    for pid in body.ids:
        await _cascade_delete_project(db, pid)
    await db.commit()


async def _cascade_delete_project(db: aiosqlite.Connection, project_id: int):
    """Cascade-delete a project and all related data."""
    # Collect ticket ids for this project
    cursor = await db.execute(
        "SELECT id FROM tickets WHERE project_id = ?", (project_id,)
    )
    ticket_ids = [r["id"] for r in await cursor.fetchall()]

    if ticket_ids:
        placeholders = ",".join("?" * len(ticket_ids))
        # Delete from tables that reference tickets but use SET NULL
        await db.execute(
            f"DELETE FROM tool_usage_log WHERE ticket_id IN ({placeholders})",
            ticket_ids,
        )
        await db.execute(
            f"DELETE FROM agent_sessions WHERE ticket_id IN ({placeholders})",
            ticket_ids,
        )

    # Delete from tables that reference project_id with SET NULL
    await db.execute(
        "DELETE FROM activity_log WHERE project_id = ?", (project_id,)
    )
    await db.execute(
        "DELETE FROM agent_sessions WHERE project_id = ?", (project_id,)
    )
    await db.execute(
        "DELETE FROM standup_entries WHERE project_id = ?", (project_id,)
    )

    # FK cascades handle: sprints, tickets, comments, blockers, ticket_metrics
    await db.execute("DELETE FROM projects WHERE id = ?", (project_id,))


@router.get("/{project_id}/stats")
async def project_stats(project_id: int, db: aiosqlite.Connection = Depends(get_db)):
    cursor = await db.execute("SELECT id, name FROM projects WHERE id = ?", (project_id,))
    project = await cursor.fetchone()
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")

    cursor = await db.execute(
        """
        SELECT status, COUNT(*) as cnt
        FROM tickets
        WHERE project_id = ?
        GROUP BY status
        """,
        (project_id,),
    )
    status_rows = await cursor.fetchall()

    cursor = await db.execute(
        """
        SELECT priority, COUNT(*) as cnt
        FROM tickets
        WHERE project_id = ?
        GROUP BY priority
        """,
        (project_id,),
    )
    priority_rows = await cursor.fetchall()

    cursor = await db.execute(
        "SELECT COUNT(*) as cnt FROM blockers b "
        "JOIN tickets t ON t.id = b.ticket_id "
        "WHERE t.project_id = ? AND b.status = 'active'",
        (project_id,),
    )
    blockers_row = await cursor.fetchone()

    return {
        "project_id": project_id,
        "project_name": project["name"],
        "tickets_by_status": {r["status"]: r["cnt"] for r in status_rows},
        "tickets_by_priority": {r["priority"]: r["cnt"] for r in priority_rows},
        "active_blockers": blockers_row["cnt"] if blockers_row else 0,
    }


@router.post("/{project_id}/split")
async def split_mixed_project(
    project_id: int,
    body: ProjectSplitRequest,
    db: aiosqlite.Connection = Depends(get_db),
    _current: dict = Depends(require_write),
):
    """Move sessions (and their unambiguous tickets) for one root_path out of a mixed project."""
    cursor = await db.execute(
        "SELECT id, name, slug, root_path, metadata FROM projects WHERE id = ?",
        (project_id,),
    )
    source = await cursor.fetchone()
    if source is None:
        raise HTTPException(status_code=404, detail="Project not found")

    target_root, target_source = resolve_project_root(body.root_path)
    if not target_root:
        raise HTTPException(status_code=422, detail="root_path must not be empty")

    # Classify sessions in source project
    cursor = await db.execute(
        "SELECT id, ticket_id, cwd FROM agent_sessions WHERE project_id = ?",
        (project_id,),
    )
    all_sessions = await cursor.fetchall()

    matched_session_ids: list[int] = []
    matched_ticket_ids: set[int] = set()
    remaining_ticket_ids: set[int] = set()

    for s in all_sessions:
        raw_cwd = (s["cwd"] or "").strip()
        s_root, s_source = resolve_project_root(raw_cwd) if raw_cwd else ("", "none")
        is_match = bool(
            s_root
            and (
                s_root == target_root
                or (s_source != "git_root" and _is_subpath(s_root, target_root))
            )
        )
        if is_match:
            matched_session_ids.append(s["id"])
            if s["ticket_id"] is not None:
                matched_ticket_ids.add(s["ticket_id"])
        else:
            if s["ticket_id"] is not None:
                remaining_ticket_ids.add(s["ticket_id"])

    if not matched_session_ids:
        raise HTTPException(
            status_code=422,
            detail=f"No sessions in project #{project_id} match root_path '{target_root}'",
        )

    # Clear source.root_path / legacy metadata.cwd if it points at the root being moved out
    source_meta_raw = source["metadata"]
    try:
        source_meta = json.loads(source_meta_raw) if source_meta_raw else {}
        if not isinstance(source_meta, dict):
            source_meta = {}
    except (json.JSONDecodeError, TypeError):
        source_meta = {}

    source_needs_clear = False
    if source["root_path"] and resolve_project_root(source["root_path"])[0] == target_root:
        source_needs_clear = True
    meta_cwd = source_meta.get("root_path") or source_meta.get("cwd") or ""
    if meta_cwd and resolve_project_root(str(meta_cwd))[0] == target_root:
        source_meta.pop("cwd", None)
        source_meta.pop("root_path", None)
        source_needs_clear = True

    if source_needs_clear:
        await db.execute(
            "UPDATE projects SET root_path = NULL, metadata = ?, updated_at = datetime('now') WHERE id = ?",
            (json.dumps(source_meta), project_id),
        )

    created_target_project = False
    if body.target_project_id is not None:
        if body.target_project_id == project_id:
            raise HTTPException(status_code=422, detail="target_project_id must differ from source project_id")
        cursor = await db.execute(
            "SELECT id, name, slug, root_path, description, status, metadata, created_at, updated_at "
            "FROM projects WHERE id = ?",
            (body.target_project_id,),
        )
        target_row = await cursor.fetchone()
        if target_row is None:
            raise HTTPException(status_code=404, detail="Target project not found")
        target_project = row_to_dict(target_row)
        # Bind target project to target_root if it has no root_path yet and no other project claims it
        if not target_project.get("root_path"):
            try:
                await db.execute(
                    "UPDATE projects SET root_path = ?, updated_at = datetime('now') WHERE id = ?",
                    (target_root, target_project["id"]),
                )
                target_project["root_path"] = target_root
            except sqlite3.IntegrityError:
                pass
    else:
        # Reuse existing project already bound to target_root, or create a new one
        cursor = await db.execute(
            "SELECT id, name, slug, root_path, description, status, metadata, created_at, updated_at "
            "FROM projects WHERE root_path = ? AND id != ? LIMIT 1",
            (target_root, project_id),
        )
        existing_target = await cursor.fetchone()
        if existing_target is not None:
            target_project = row_to_dict(existing_target)
        else:
            new_name, new_slug = await choose_unique_label(
                db,
                target_root,
                preferred_name=body.name,
                preferred_slug=body.slug,
            )
            meta = json.dumps({
                "cwd": target_root,
                "root_path": target_root,
                "identity_source": target_source,
                "split_from_project_id": project_id,
            })
            try:
                cursor = await db.execute(
                    """INSERT INTO projects (name, slug, root_path, description, status, metadata)
                       VALUES (?, ?, ?, ?, 'active', ?)
                       RETURNING id, name, slug, root_path, description, status, metadata, created_at, updated_at""",
                    (
                        new_name,
                        new_slug,
                        target_root,
                        f"Split from project '{source['name']}' for {target_root}",
                        meta,
                    ),
                )
                target_project = row_to_dict(await cursor.fetchone())
                created_target_project = True
            except sqlite3.IntegrityError as exc:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))

    target_project_id = target_project["id"]

    # Move matching sessions
    s_placeholders = ",".join("?" * len(matched_session_ids))
    await db.execute(
        f"UPDATE agent_sessions SET project_id = ? WHERE id IN ({s_placeholders})",
        [target_project_id, *matched_session_ids],
    )

    # Move only tickets belonging to source project that are NOT shared with remaining sessions
    shared_ticket_ids = sorted(matched_ticket_ids & remaining_ticket_ids)
    movable_ticket_ids = sorted(matched_ticket_ids - remaining_ticket_ids)
    tickets_moved = 0

    if movable_ticket_ids:
        t_placeholders = ",".join("?" * len(movable_ticket_ids))
        cursor = await db.execute(
            f"UPDATE tickets SET project_id = ?, sprint_id = NULL, updated_at = datetime('now') "
            f"WHERE project_id = ? AND id IN ({t_placeholders})",
            [target_project_id, project_id, *movable_ticket_ids],
        )
        tickets_moved = cursor.rowcount

    await log_activity(
        db,
        event_type="project.split",
        entity_type="project",
        entity_id=project_id,
        agent_id=None,
        project_id=target_project_id,
        old_value=str(project_id),
        new_value=str(target_project_id),
        summary=(
            f"Split {len(matched_session_ids)} session(s) and {tickets_moved} ticket(s) "
            f"for '{target_root}' from project #{project_id} to #{target_project_id}"
        ),
    )
    await db.commit()

    return {
        "source_project_id": project_id,
        "target_project": target_project,
        "root_path": target_root,
        "sessions_moved": len(matched_session_ids),
        "tickets_moved": tickets_moved,
        "shared_ticket_ids": shared_ticket_ids,
        "created_target_project": created_target_project,
    }

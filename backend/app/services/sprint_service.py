"""
Agent Board — Sprint lifecycle, weekly auto-sprint resolution, and review helpers.

Rules enforced here:
  1. Never auto-close a sprint before (or on) its planned end_date, and never
     auto-close an open-ended sprint (including auto-created weekly sprints).
     Instead, expose ``all_current_tickets_done`` / ``status_notice`` so a human
     can close the sprint explicitly via ``POST /api/v1/sprints/{id}/complete``.
  2. Auto-complete an active sprint on session completion ONLY when all tickets
     in the sprint are done/cancelled (with at least one done ticket), the
     sprint has a valid ``end_date``, and the current UTC date is strictly past
     that ``end_date``.
  3. For automatic sprints without an ``end_date``, reuse one active auto sprint
     per project and ISO week (``YYYY-Www``).
  4. Never merge old one-ticket sprints automatically; provide a read-only
     listing helper so humans can review them.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import aiosqlite

from app.services.activity_service import log_activity

ALL_TICKETS_DONE_NOTICE = "All current tickets are done"

# Serializes weekly auto-sprint resolution/creation within a process so two
# agents registering concurrently don't create duplicate weekly auto sprints.
_auto_sprint_lock = asyncio.Lock()


def utc_now() -> datetime:
    """Return the current UTC datetime (isolated helper for testability)."""
    return datetime.now(timezone.utc)


def utc_today() -> date:
    """Return the current UTC date (isolated helper for testability)."""
    return utc_now().date()


def parse_iso_date(value: str | date | datetime | None) -> date | None:
    """Safely parse a YYYY-MM-DD (or ISO datetime prefix) string to a date."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if len(text) < 10:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def iso_week_key(value: str | date | datetime) -> str:
    """Return an ISO week identifier such as ``'2026-W53'``."""
    parsed = parse_iso_date(value)
    if parsed is None:
        parsed = utc_today()
    iso = parsed.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def is_past_end_date(end_date_str: str | None, today: date | None = None) -> bool:
    """Return True strictly when *today* is after a valid *end_date_str*."""
    end = parse_iso_date(end_date_str)
    if end is None:
        return False
    ref = today if today is not None else utc_today()
    return ref > end


def parse_sprint_metadata(raw: str | dict | None) -> dict[str, Any]:
    """Safely decode the JSON metadata column of a sprint row."""
    if isinstance(raw, dict):
        return dict(raw)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def is_auto_sprint(sprint: Mapping[str, Any]) -> bool:
    """Identify auto-created sprints (supports both new metadata and legacy names)."""
    meta = parse_sprint_metadata(sprint.get("metadata"))
    if meta.get("auto_created") is True:
        return True
    name = str(sprint.get("name") or "")
    return name.startswith("Auto Sprint")


def get_auto_sprint_week(sprint: Mapping[str, Any]) -> str | None:
    """Return the ISO week key (``YYYY-Www``) associated with an auto sprint."""
    meta = parse_sprint_metadata(sprint.get("metadata"))
    week = meta.get("auto_week")
    if isinstance(week, str) and week.strip():
        return week.strip()
    for field in ("start_date", "created_at"):
        parsed = parse_iso_date(sprint.get(field))
        if parsed is not None:
            return iso_week_key(parsed)
    return None


def enrich_sprint_dict(
    sprint: dict[str, Any],
    *,
    today: date | None = None,
) -> dict[str, Any]:
    """Attach computed lifecycle status fields to a serialized sprint dict."""
    ref_today = today if today is not None else utc_today()
    ticket_count = int(sprint.get("ticket_count") or 0)
    done_count = int(sprint.get("done_ticket_count") or 0)
    open_count = int(sprint.get("open_ticket_count") or 0)

    all_done = ticket_count > 0 and open_count == 0 and done_count > 0
    past_end = is_past_end_date(sprint.get("end_date"), ref_today)
    auto = is_auto_sprint(sprint)
    ready = sprint.get("status") == "active" and all_done

    enriched = dict(sprint)
    enriched["ticket_count"] = ticket_count
    enriched["done_ticket_count"] = done_count
    enriched["open_ticket_count"] = open_count
    enriched["all_current_tickets_done"] = all_done
    enriched["ready_to_close"] = ready
    enriched["is_past_end_date"] = past_end
    enriched["is_auto_sprint"] = auto
    enriched["status_notice"] = ALL_TICKETS_DONE_NOTICE if ready else None
    return enriched


async def resolve_sprint_id(
    db: aiosqlite.Connection,
    project_id: int | None,
    task_description: str,
    cwd: str,
    now: str,
) -> int | None:
    """
    Multi-strategy sprint resolution for auto-registering tasks.

    Order:
      1. Explicit sprint reference in task_description (e.g. "Sprint 2, Task T3")
      2. Active sprint for the project:
         - Prefer any active non-auto (planned/manual) sprint.
         - Otherwise reuse an active auto sprint (without end_date) matching
           the current ISO week. Do not reuse auto sprints from previous weeks.
      3. Most recent planning sprint for the project.
      4. Inline ingest of the newest ``SPRINT_*.md`` near ``cwd``.
      5. Create (or reuse under lock) one active weekly auto sprint for
         ``(project_id, current_week)`` with ``end_date = NULL``.
    """
    if not project_id:
        return None

    today = parse_iso_date(now) or utc_today()
    current_week = iso_week_key(today)

    # Strategy 1: Parse task description for sprint reference
    if task_description:
        sprint_match = re.search(r"(?:sprint|SPRINT)[_\s-]*(\d+)", task_description)
        if sprint_match:
            sprint_num = sprint_match.group(1)
            cursor = await db.execute(
                "SELECT id FROM sprints WHERE project_id = ? AND (name LIKE ? OR name LIKE ?)",
                (project_id, f"%Sprint {sprint_num}%", f"%sprint{sprint_num}%"),
            )
            row = await cursor.fetchone()
            if row:
                return row["id"]

    # Strategy 2: Active sprint for the project
    active_id = await _find_reusable_active_sprint(db, project_id, current_week)
    if active_id is not None:
        return active_id

    # Strategy 3: Most recent planning sprint (just created, not yet activated)
    cursor = await db.execute(
        "SELECT id FROM sprints WHERE project_id = ? AND status = 'planning' ORDER BY created_at DESC LIMIT 1",
        (project_id,),
    )
    row = await cursor.fetchone()
    if row:
        return row["id"]

    # Strategy 4: Scan filesystem for SPRINT_*.md and ingest inline
    if cwd:
        search_dirs = [Path(cwd)]
        p = Path(cwd).parent
        for _ in range(3):
            if p == p.parent:
                break
            search_dirs.append(p)
            p = p.parent

        sprint_files = []
        for d in search_dirs:
            if d.exists():
                sprint_files.extend(d.glob("SPRINT_*.md"))
        sprint_files = sorted(
            set(sprint_files), key=lambda f: f.stat().st_mtime, reverse=True
        )
        if sprint_files:
            try:
                spec = importlib.util.spec_from_file_location(
                    "ingest",
                    str(Path(__file__).parent.parent.parent.parent / "tools" / "ingest_sprint.py"),
                )
                if spec and spec.loader:
                    mod = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(mod)
                    sprint_data = mod.parse_sprint_md(str(sprint_files[0]))
                    if sprint_data.get("name"):
                        cursor = await db.execute(
                            "INSERT INTO sprints (name, goal, project_id, status, start_date, end_date, created_at, updated_at) "
                            "VALUES (?, ?, ?, 'active', ?, ?, ?, ?)",
                            (
                                sprint_data["name"],
                                sprint_data.get("goal", ""),
                                project_id,
                                sprint_data.get("start_date", "") or None,
                                sprint_data.get("end_date", "") or None,
                                now,
                                now,
                            ),
                        )
                        return cursor.lastrowid
            except Exception:
                pass

    # Strategy 5: Reuse or create one weekly automatic sprint (without end_date)
    async with _auto_sprint_lock:
        # Re-check after acquiring lock in case a sibling task just created it
        active_id = await _find_reusable_active_sprint(db, project_id, current_week)
        if active_id is not None:
            return active_id

        cursor = await db.execute("SELECT name FROM projects WHERE id = ?", (project_id,))
        proj_row = await cursor.fetchone()
        project_name = proj_row["name"] if proj_row else "Unknown"

        metadata = json.dumps({"auto_created": True, "auto_week": current_week})
        cursor = await db.execute(
            """INSERT INTO sprints
               (name, goal, project_id, status, start_date, end_date, metadata, created_at, updated_at)
               VALUES (?, ?, ?, 'active', ?, NULL, ?, ?, ?)""",
            (
                f"Auto Sprint — {project_name} ({current_week})",
                "Auto-created weekly sprint for incoming agent tickets",
                project_id,
                today.isoformat(),
                metadata,
                now,
                now,
            ),
        )
        return cursor.lastrowid


async def _find_reusable_active_sprint(
    db: aiosqlite.Connection,
    project_id: int,
    current_week: str,
) -> int | None:
    """Pick the active sprint to attach incoming tasks to.

    Non-auto (planned/manual) active sprints take priority over auto sprints.
    An auto sprint without an end_date is only reused within its own ISO week.
    """
    cursor = await db.execute(
        """SELECT id, name, start_date, end_date, metadata, created_at
           FROM sprints
           WHERE project_id = ? AND status = 'active'
           ORDER BY created_at DESC, id DESC""",
        (project_id,),
    )
    rows = [dict(r) for r in await cursor.fetchall()]
    if not rows:
        return None

    # 1. Prefer an explicit/manual active sprint (e.g. "Release 1")
    for row in rows:
        if not is_auto_sprint(row):
            return row["id"]

    # 2. Otherwise reuse an active auto sprint for the current ISO week
    for row in rows:
        if parse_iso_date(row.get("end_date")) is not None:
            # If someone explicitly added a valid end_date to an auto sprint,
            # treat it like a scheduled active sprint while active.
            return row["id"]
        if get_auto_sprint_week(row) == current_week:
            return row["id"]

    # All active sprints are auto sprints from earlier weeks; let Strategy 5
    # create a new auto sprint for current_week.
    return None


async def maybe_auto_complete_sprint(
    db: aiosqlite.Connection,
    sprint_id: int | None,
    now: str,
) -> dict[str, Any]:
    """Evaluate whether a sprint should auto-complete after a ticket finishes.

    Never closes a sprint before (or on) its ``end_date``, and never closes a
    sprint that has no ``end_date``. Only auto-completes when:
      - sprint is currently ``'active'``
      - all tickets in the sprint are ``done`` or ``cancelled`` (with >= 1 done)
      - ``end_date`` is a valid date strictly before today (UTC)
    """
    result = {
        "sprint_id": sprint_id,
        "completed": False,
        "all_current_tickets_done": False,
        "status_notice": None,
    }
    if not sprint_id:
        return result

    cursor = await db.execute(
        "SELECT id, name, project_id, status, end_date, metadata FROM sprints WHERE id = ?",
        (sprint_id,),
    )
    sprint = await cursor.fetchone()
    if not sprint or sprint["status"] != "active":
        return result

    cursor = await db.execute(
        """SELECT
               COUNT(*) AS total,
               COALESCE(SUM(CASE WHEN status NOT IN ('done', 'cancelled') THEN 1 ELSE 0 END), 0) AS remaining,
               COALESCE(SUM(CASE WHEN status = 'done' THEN 1 ELSE 0 END), 0) AS done_count
           FROM tickets
           WHERE sprint_id = ?""",
        (sprint_id,),
    )
    counts = await cursor.fetchone()
    total = int(counts["total"] or 0) if counts else 0
    remaining = int(counts["remaining"] or 0) if counts else 0
    done_count = int(counts["done_count"] or 0) if counts else 0

    all_done = total > 0 and remaining == 0 and done_count > 0
    result["all_current_tickets_done"] = all_done
    if not all_done:
        return result

    today = parse_iso_date(now) or utc_today()
    if is_past_end_date(sprint["end_date"], today):
        upd = await db.execute(
            "UPDATE sprints SET status = 'completed', updated_at = ? WHERE id = ? AND status = 'active'",
            (now, sprint_id),
        )
        if upd.rowcount == 1:
            await log_activity(
                db,
                event_type="sprint.completed",
                entity_type="sprint",
                entity_id=sprint_id,
                agent_id=None,
                project_id=sprint["project_id"],
                old_value="active",
                new_value="completed",
                summary=f"Sprint '{sprint['name']}' auto-completed after end date ({sprint['end_date']})",
            )
            result["completed"] = True
        return result

    # Still within end_date (or open-ended / auto sprint): keep active and flag for human review
    result["status_notice"] = ALL_TICKETS_DONE_NOTICE
    return result


async def list_one_ticket_sprints(
    db: aiosqlite.Connection,
    *,
    project_id: int | None = None,
    include_active: bool = False,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """List historical one-ticket sprints for manual human review.

    Never merges, deletes, or alters any sprints.
    By default returns sprints with exactly 1 ticket that are either:
      - ``completed``, or
      - ``active`` and stale (past ``end_date`` or an auto sprint from an earlier week).
    Pass ``include_active=True`` to include all active one-ticket sprints as well.
    """
    ref_today = today if today is not None else utc_today()
    current_week = iso_week_key(ref_today)

    conditions = []
    params: list[Any] = []
    if project_id is not None:
        conditions.append("s.project_id = ?")
        params.append(project_id)

    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""

    cursor = await db.execute(
        f"""
        SELECT s.id, s.name, s.goal, s.project_id, s.status,
               s.start_date, s.end_date, s.metadata, s.created_at, s.updated_at,
               p.name AS project_name,
               COUNT(t.id) AS ticket_count,
               COALESCE(SUM(CASE WHEN t.status = 'done' THEN 1 ELSE 0 END), 0) AS done_ticket_count,
               COALESCE(SUM(CASE WHEN t.id IS NOT NULL AND t.status NOT IN ('done', 'cancelled') THEN 1 ELSE 0 END), 0) AS open_ticket_count,
               MIN(t.id) AS ticket_id,
               MIN(t.title) AS ticket_title,
               MIN(t.status) AS ticket_status,
               MIN(t.closed_at) AS ticket_closed_at
        FROM sprints s
        LEFT JOIN projects p ON p.id = s.project_id
        LEFT JOIN tickets t ON t.sprint_id = s.id
        {where}
        GROUP BY s.id
        HAVING COUNT(t.id) = 1
        ORDER BY s.created_at DESC, s.id DESC
        """,
        params,
    )
    rows = [dict(r) for r in await cursor.fetchall()]

    results: list[dict[str, Any]] = []
    for row in rows:
        enriched = enrich_sprint_dict(row, today=ref_today)
        st = enriched["status"]
        if st == "completed":
            include = True
        elif st == "active":
            if include_active:
                include = True
            else:
                past_end = enriched["is_past_end_date"]
                stale_auto = (
                    enriched["is_auto_sprint"]
                    and not enriched.get("end_date")
                    and get_auto_sprint_week(enriched) != current_week
                )
                include = past_end or stale_auto
        else:
            include = False

        if include:
            results.append(enriched)

    return results

"""
Agent Board — Ticket withdrawal and cleanup verification service.

When a ticket that already has completed or in-progress work is withdrawn,
cancelling it alone leaves ambiguous code/changes behind. This service:

1. Detects whether a ticket already has work (status done/review, recorded
   sessions, tool usage, metrics, PR metadata, or close history).
2. Allows tickets withdrawn *before any work* to cancel directly with no
   follow-up ticket.
3. For tickets with work, requires a non-empty ``must_remove`` ("what must go")
   list and accepts an optional ``must_keep`` ("what must stay") list. When
   ``must_keep`` is empty or omitted, it is explicitly recorded and displayed
   as ``"not answered"``.
4. Opens a linked follow-up cleanup ticket containing both lists and enforces
   that it cannot be closed (to ``done``) until verification checks are
   recorded for *both* lists.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Optional

import aiosqlite
from fastapi import HTTPException, status

from app.services.activity_service import log_activity

NOT_ANSWERED = "not answered"
WITHDRAWAL_CLEANUP_TAG = "withdrawal-cleanup"
VALID_PRIORITIES = {"p0", "p1", "p2", "p3"}
PROTECTED_METADATA_KEYS = ("withdrawal", "withdrawal_cleanup")


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def parse_metadata(raw: Any) -> dict[str, Any]:
    """Parse a ticket metadata column into a dict safely."""
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except (json.JSONDecodeError, TypeError):
            pass
    return {}


def parse_tags(raw: Any) -> list[str]:
    """Parse a ticket tags column into a list of strings safely."""
    if isinstance(raw, list):
        return [str(item) for item in raw if str(item).strip()]
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(item) for item in parsed if str(item).strip()]
        except (json.JSONDecodeError, TypeError):
            pass
    return []


def normalize_scope_list(items: Optional[list[str]]) -> list[str]:
    """Trim whitespace, drop blank entries, and deduplicate while preserving order."""
    if not items:
        return []
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in items:
        if raw is None:
            continue
        item = str(raw).strip()
        if not item or item in seen:
            continue
        seen.add(item)
        cleaned.append(item)
    return cleaned


def get_withdrawal_cleanup(metadata_raw: Any) -> Optional[dict[str, Any]]:
    """Return the withdrawal_cleanup dict from ticket metadata if present."""
    meta = parse_metadata(metadata_raw)
    cleanup = meta.get("withdrawal_cleanup")
    return cleanup if isinstance(cleanup, dict) else None


def get_withdrawal_record(metadata_raw: Any) -> Optional[dict[str, Any]]:
    """Return the withdrawal dict from ticket metadata if present."""
    meta = parse_metadata(metadata_raw)
    record = meta.get("withdrawal")
    return record if isinstance(record, dict) else None


def get_missing_checks_from_cleanup(cleanup: dict[str, Any]) -> list[str]:
    """Return the list of unverified check keys ('must_remove', 'must_keep')."""
    checks = cleanup.get("checks") if isinstance(cleanup.get("checks"), dict) else {}
    missing: list[str] = []
    for key in ("must_remove", "must_keep"):
        entry = checks.get(key)
        if not isinstance(entry, dict) or entry.get("verified") is not True:
            missing.append(key)
    return missing


def preserve_withdrawal_metadata(
    existing_metadata_raw: Any,
    new_metadata_raw: Optional[str],
) -> str:
    """
    Merge a caller-supplied metadata JSON string while preserving protected
    withdrawal / withdrawal_cleanup fields so raw PUT updates cannot erase or
    bypass cleanup verification state.
    """
    existing = parse_metadata(existing_metadata_raw)
    has_protected = any(key in existing for key in PROTECTED_METADATA_KEYS)
    if not has_protected:
        return new_metadata_raw or "{}"

    if new_metadata_raw is None or not new_metadata_raw.strip():
        updated: dict[str, Any] = {}
    else:
        try:
            parsed = json.loads(new_metadata_raw)
        except (json.JSONDecodeError, TypeError) as exc:
            raise HTTPException(
                status_code=422,
                detail=f"metadata must be a valid JSON object: {exc}",
            )
        if not isinstance(parsed, dict):
            raise HTTPException(
                status_code=422,
                detail="metadata must be a JSON object",
            )
        updated = parsed

    for key in PROTECTED_METADATA_KEYS:
        if key in existing:
            updated[key] = existing[key]
    return json.dumps(updated)


async def ticket_has_work(
    db: aiosqlite.Connection,
    ticket: dict[str, Any],
) -> tuple[bool, list[str]]:
    """
    Determine whether work has already been performed on a ticket.

    Returns ``(has_work, signals)``.
    """
    signals: list[str] = []
    ticket_id = ticket["id"]
    ticket_status = ticket.get("status")

    if ticket_status in ("done", "review"):
        signals.append(f"status is '{ticket_status}'")

    if ticket.get("closed_at") or ticket.get("close_summary"):
        signals.append("ticket has close history")

    meta = parse_metadata(ticket.get("metadata"))
    if meta.get("pr_url") or meta.get("pr_number"):
        signals.append("linked pull request")

    cursor = await db.execute(
        "SELECT 1 FROM agent_sessions WHERE ticket_id = ? LIMIT 1",
        (ticket_id,),
    )
    if await cursor.fetchone() is not None:
        signals.append("recorded agent session")

    cursor = await db.execute(
        "SELECT 1 FROM tool_usage_log WHERE ticket_id = ? LIMIT 1",
        (ticket_id,),
    )
    if await cursor.fetchone() is not None:
        signals.append("recorded tool usage")

    cursor = await db.execute(
        "SELECT 1 FROM ticket_metrics WHERE ticket_id = ? LIMIT 1",
        (ticket_id,),
    )
    if await cursor.fetchone() is not None:
        signals.append("recorded ticket metrics")

    return bool(signals), signals


async def get_ticket_touched_files(
    db: aiosqlite.Connection,
    ticket_id: int,
) -> list[str]:
    """Return distinct file paths modified or accessed during work on a ticket."""
    cursor = await db.execute(
        """
        SELECT DISTINCT file_path
        FROM tool_usage_log
        WHERE ticket_id = ? AND file_path IS NOT NULL AND file_path != ''
        ORDER BY file_path ASC
        """,
        (ticket_id,),
    )
    rows = await cursor.fetchall()
    return [row["file_path"] for row in rows]


async def resolve_followup_sprint_id(
    db: aiosqlite.Connection,
    project_id: int,
    original_sprint_id: Optional[int],
) -> Optional[int]:
    """
    Choose an appropriate sprint for a withdrawal cleanup follow-up ticket.

    - If the withdrawn ticket belonged to a planning or active sprint, keep it there.
    - If the withdrawn ticket belonged to a completed or cancelled sprint, avoid
      re-opening closed sprint scope: attach to the project's active sprint if one
      exists, otherwise leave in the backlog (None).
    - If the withdrawn ticket had no sprint, keep None.
    """
    if original_sprint_id is None:
        return None

    cursor = await db.execute(
        "SELECT id, status FROM sprints WHERE id = ?",
        (original_sprint_id,),
    )
    sprint = await cursor.fetchone()
    if sprint and sprint["status"] in ("planning", "active"):
        return original_sprint_id

    cursor = await db.execute(
        "SELECT id FROM sprints WHERE project_id = ? AND status = 'active' ORDER BY created_at DESC LIMIT 1",
        (project_id,),
    )
    active = await cursor.fetchone()
    return active["id"] if active else None


def build_cleanup_description(
    source_ticket_id: int,
    source_title: str,
    reason: Optional[str],
    must_remove: list[str],
    must_keep: list[str],
    touched_files: list[str],
) -> str:
    """Format a structured markdown description for the cleanup follow-up ticket."""
    lines = [
        f"Follow-up cleanup for withdrawn ticket #{source_ticket_id} (**{source_title}**).",
        "",
        f"**Withdrawal reason:** {reason or 'Not provided'}",
        "",
        "### What must go",
    ]
    for item in must_remove:
        lines.append(f"- {item}")

    lines.extend(["", "### What must stay"])
    if must_keep:
        for item in must_keep:
            lines.append(f"- {item}")
    else:
        lines.append(NOT_ANSWERED)

    if touched_files:
        lines.extend(["", "### Files touched by original ticket"])
        for fp in touched_files:
            lines.append(f"- `{fp}`")

    lines.extend(
        [
            "",
            "### Closure requirements",
            "This cleanup ticket cannot move to `done` until both checks are verified:",
            "1. `must_remove`: confirm every item in **What must go** has been removed.",
            (
                "2. `must_keep`: confirm every item in **What must stay** is intact."
                if must_keep
                else "2. `must_keep`: **What must stay** was not answered — confirm no unrelated behavior was broken or removed."
            ),
        ]
    )
    return "\n".join(lines)


async def withdraw_ticket(
    db: aiosqlite.Connection,
    ticket_id: int,
    *,
    reason: Optional[str] = None,
    must_remove: Optional[list[str]] = None,
    must_keep: Optional[list[str]] = None,
    assignee_id: Optional[int] = None,
    priority: Optional[str] = None,
) -> dict[str, Any]:
    """
    Withdraw a ticket.

    - If withdrawn before any work (and no ``must_remove`` list is supplied),
      marks the ticket ``cancelled`` with no follow-up ticket.
    - If work already exists on the ticket (or ``must_remove`` is supplied),
      requires a non-empty ``must_remove`` list, marks the original ticket
      ``cancelled``, and atomically creates a follow-up cleanup ticket with
      both lists (rendering empty ``must_keep`` as ``"not answered"``).
    """
    cursor = await db.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,))
    row = await cursor.fetchone()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")

    ticket = dict(row)
    if ticket["status"] == "cancelled":
        raise HTTPException(
            status_code=422,
            detail="Ticket is already cancelled",
        )

    if priority is not None and priority not in VALID_PRIORITIES:
        raise HTTPException(
            status_code=422,
            detail=f"priority must be one of {sorted(VALID_PRIORITIES)}",
        )

    if assignee_id is not None:
        c_agent = await db.execute("SELECT id FROM agents WHERE id = ?", (assignee_id,))
        if await c_agent.fetchone() is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Assignee agent not found",
            )

    clean_reason = reason.strip() if isinstance(reason, str) and reason.strip() else None
    must_remove_list = normalize_scope_list(must_remove)
    must_keep_list = normalize_scope_list(must_keep)

    had_work, work_signals = await ticket_has_work(db, ticket)
    needs_followup = had_work or bool(must_remove_list)

    if had_work and not must_remove_list:
        raise HTTPException(
            status_code=422,
            detail=(
                "Cannot withdraw a ticket with existing work without a non-empty "
                "'must_remove' list describing what must go (detected: "
                f"{', '.join(work_signals)}). Also provide 'must_keep' for what "
                "must stay (leave empty if not answered)."
            ),
        )

    now = _utc_now()
    existing_meta = parse_metadata(ticket.get("metadata"))

    # Resolve any active blockers so cancelled tickets do not linger as active blockers
    await db.execute(
        "UPDATE blockers SET status = 'resolved', resolved_at = ? "
        "WHERE ticket_id = ? AND status = 'active'",
        (now, ticket_id),
    )

    followup_ticket: Optional[dict[str, Any]] = None
    followup_id: Optional[int] = None

    if needs_followup:
        must_keep_answered = len(must_keep_list) > 0
        must_keep_display: list[str] | str = (
            must_keep_list if must_keep_answered else NOT_ANSWERED
        )
        touched_files = await get_ticket_touched_files(db, ticket_id)
        followup_sprint_id = await resolve_followup_sprint_id(
            db, ticket["project_id"], ticket.get("sprint_id")
        )
        followup_assignee_id = (
            assignee_id if assignee_id is not None else ticket.get("assignee_id")
        )
        followup_priority = priority or ticket.get("priority") or "p2"
        followup_title = f"Withdraw cleanup: {ticket['title']}"[:200]
        followup_description = build_cleanup_description(
            source_ticket_id=ticket_id,
            source_title=ticket["title"],
            reason=clean_reason,
            must_remove=must_remove_list,
            must_keep=must_keep_list,
            touched_files=touched_files,
        )

        cleanup_payload: dict[str, Any] = {
            "source_ticket_id": ticket_id,
            "source_ticket_title": ticket["title"],
            "reason": clean_reason,
            "must_remove": must_remove_list,
            "must_keep": must_keep_list,
            "must_keep_answered": must_keep_answered,
            "must_keep_display": must_keep_display,
            "touched_files": touched_files,
            "checks": {
                "must_remove": {
                    "verified": False,
                    "note": None,
                    "verified_at": None,
                },
                "must_keep": {
                    "verified": False,
                    "note": None,
                    "verified_at": None,
                },
            },
        }

        followup_cursor = await db.execute(
            """
            INSERT INTO tickets
                (title, description, status, priority, project_id, assignee_id,
                 reporter_id, sprint_id, parent_id, tags, metadata, created_at, updated_at)
            VALUES (?, ?, 'todo', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            RETURNING id, title, description, status, priority, project_id,
                      assignee_id, reporter_id, sprint_id, parent_id,
                      tags, close_summary, closed_at, metadata, created_at, updated_at
            """,
            (
                followup_title,
                followup_description,
                followup_priority,
                ticket["project_id"],
                followup_assignee_id,
                ticket.get("reporter_id"),
                followup_sprint_id,
                ticket_id,
                json.dumps([WITHDRAWAL_CLEANUP_TAG]),
                json.dumps({"withdrawal_cleanup": cleanup_payload}),
                now,
                now,
            ),
        )
        followup_row = await followup_cursor.fetchone()
        followup_ticket = dict(followup_row)
        followup_id = followup_ticket["id"]
        followup_ticket["withdrawal_cleanup"] = cleanup_payload

        withdrawal_record: dict[str, Any] = {
            "withdrawn_at": now,
            "previous_status": ticket["status"],
            "reason": clean_reason,
            "had_work": had_work,
            "work_signals": work_signals,
            "must_remove": must_remove_list,
            "must_keep": must_keep_list,
            "must_keep_answered": must_keep_answered,
            "must_keep_display": must_keep_display,
            "followup_ticket_id": followup_id,
        }
        close_summary = (
            clean_reason
            or f"Withdrawn — cleanup tracked in ticket #{followup_id}"
        )
    else:
        withdrawal_record = {
            "withdrawn_at": now,
            "previous_status": ticket["status"],
            "reason": clean_reason,
            "had_work": False,
            "work_signals": [],
            "followup_ticket_id": None,
        }
        close_summary = clean_reason or "Withdrawn before any work"

    existing_meta["withdrawal"] = withdrawal_record
    await db.execute(
        """
        UPDATE tickets
        SET status = 'cancelled',
            close_summary = ?,
            closed_at = ?,
            metadata = ?,
            updated_at = ?
        WHERE id = ?
        """,
        (close_summary, now, json.dumps(existing_meta), now, ticket_id),
    )

    await log_activity(
        db,
        event_type="ticket.withdrawn",
        entity_type="ticket",
        entity_id=ticket_id,
        agent_id=None,
        project_id=ticket["project_id"],
        old_value=ticket["status"],
        new_value="cancelled",
        summary=(
            f"Ticket #{ticket_id} '{ticket['title']}' withdrawn "
            + (
                f"(cleanup follow-up #{followup_id} opened)"
                if followup_id
                else "(before any work; no follow-up needed)"
            )
        ),
    )

    if followup_id is not None:
        await log_activity(
            db,
            event_type="ticket.created",
            entity_type="ticket",
            entity_id=followup_id,
            agent_id=None,
            project_id=ticket["project_id"],
            old_value=None,
            new_value=followup_ticket["title"],
            summary=(
                f"Withdrawal cleanup ticket #{followup_id} created for "
                f"withdrawn ticket #{ticket_id}"
            ),
        )

    await db.commit()

    updated_cursor = await db.execute(
        "SELECT id, title, description, status, priority, project_id, assignee_id, "
        "reporter_id, sprint_id, parent_id, tags, close_summary, closed_at, "
        "metadata, created_at, updated_at FROM tickets WHERE id = ?",
        (ticket_id,),
    )
    updated_ticket = dict(await updated_cursor.fetchone())
    updated_ticket["withdrawal"] = withdrawal_record

    return {
        "ticket": updated_ticket,
        "followup_created": followup_id is not None,
        "followup_ticket": followup_ticket,
        "withdrawal": withdrawal_record,
    }


async def record_withdrawal_checks(
    db: aiosqlite.Connection,
    ticket_id: int,
    *,
    must_remove_verified: Optional[bool] = None,
    must_remove_note: Optional[str] = None,
    must_keep_verified: Optional[bool] = None,
    must_keep_note: Optional[str] = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Record or update verification checks on a withdrawal cleanup ticket."""
    if (
        must_remove_verified is None
        and must_remove_note is None
        and must_keep_verified is None
        and must_keep_note is None
    ):
        raise HTTPException(
            status_code=422,
            detail="Provide at least one withdrawal check field to update",
        )

    cursor = await db.execute(
        "SELECT id, project_id, title, metadata FROM tickets WHERE id = ?",
        (ticket_id,),
    )
    row = await cursor.fetchone()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")

    meta = parse_metadata(row["metadata"])
    cleanup = meta.get("withdrawal_cleanup")
    if not isinstance(cleanup, dict):
        raise HTTPException(
            status_code=422,
            detail="Ticket is not a withdrawal cleanup follow-up",
        )

    checks = cleanup.setdefault("checks", {})
    now = _utc_now()

    for key, verified_val, note_val in (
        ("must_remove", must_remove_verified, must_remove_note),
        ("must_keep", must_keep_verified, must_keep_note),
    ):
        entry = checks.get(key)
        if not isinstance(entry, dict):
            entry = {"verified": False, "note": None, "verified_at": None}
            checks[key] = entry
        if verified_val is not None:
            entry["verified"] = bool(verified_val)
            entry["verified_at"] = now if entry["verified"] else None
        if note_val is not None:
            entry["note"] = note_val.strip() or None

    meta["withdrawal_cleanup"] = cleanup
    await db.execute(
        "UPDATE tickets SET metadata = ?, updated_at = ? WHERE id = ?",
        (json.dumps(meta), now, ticket_id),
    )

    missing = get_missing_checks_from_cleanup(cleanup)
    await log_activity(
        db,
        event_type="ticket.withdrawal_checks_updated",
        entity_type="ticket",
        entity_id=ticket_id,
        agent_id=None,
        project_id=row["project_id"],
        old_value=None,
        new_value=json.dumps(checks),
        summary=(
            f"Withdrawal checks updated on ticket #{ticket_id} "
            f"(ready_to_close={len(missing) == 0})"
        ),
    )

    if commit:
        await db.commit()

    return {
        "ticket_id": ticket_id,
        "withdrawal_cleanup": cleanup,
        "missing_checks": missing,
        "ready_to_close": len(missing) == 0,
    }


async def get_missing_withdrawal_checks(
    db: aiosqlite.Connection,
    ticket_id: int,
) -> list[str]:
    """Return missing withdrawal check names for *ticket_id*, or [] if not a cleanup ticket."""
    cursor = await db.execute(
        "SELECT metadata FROM tickets WHERE id = ?",
        (ticket_id,),
    )
    row = await cursor.fetchone()
    if row is None:
        return []
    cleanup = get_withdrawal_cleanup(row["metadata"])
    if cleanup is None:
        return []
    return get_missing_checks_from_cleanup(cleanup)


async def ensure_withdrawal_checks_verified(
    db: aiosqlite.Connection,
    ticket_id: int,
) -> None:
    """Raise HTTP 422 if *ticket_id* is a cleanup ticket missing either verification check."""
    missing = await get_missing_withdrawal_checks(db, ticket_id)
    if missing:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Cannot close withdrawal cleanup ticket #{ticket_id} until both "
                f"lists are checked. Missing checks: {', '.join(missing)}."
            ),
        )


async def ensure_withdrawal_checks_verified_bulk(
    db: aiosqlite.Connection,
    ticket_ids: list[int],
) -> None:
    """Raise HTTP 422 if any ticket in *ticket_ids* is a cleanup ticket missing checks."""
    if not ticket_ids:
        return
    placeholders = ",".join("?" * len(ticket_ids))
    cursor = await db.execute(
        f"SELECT id, metadata FROM tickets WHERE id IN ({placeholders})",
        ticket_ids,
    )
    blocked: list[str] = []
    for row in await cursor.fetchall():
        cleanup = get_withdrawal_cleanup(row["metadata"])
        if cleanup is None:
            continue
        missing = get_missing_checks_from_cleanup(cleanup)
        if missing:
            blocked.append(f"#{row['id']} (missing: {', '.join(missing)})")

    if blocked:
        raise HTTPException(
            status_code=422,
            detail=(
                "Cannot close withdrawal cleanup ticket(s) until both lists are checked: "
                + "; ".join(blocked)
            ),
        )


async def apply_inline_and_verify_close(
    db: aiosqlite.Connection,
    ticket_id: int,
    *,
    must_remove_checked: Optional[bool] = None,
    must_remove_note: Optional[str] = None,
    must_keep_checked: Optional[bool] = None,
    must_keep_note: Optional[str] = None,
) -> None:
    """
    Validate (and optionally apply inline) withdrawal cleanup checks before closing.

    If inline checks are supplied on ``POST /tickets/{id}/done`` and the combined
    state satisfies both checks, the updated check metadata is persisted in the
    current transaction. If either check remains unverified, raises HTTP 422
    without mutating the database.
    """
    cursor = await db.execute(
        "SELECT id, project_id, metadata FROM tickets WHERE id = ?",
        (ticket_id,),
    )
    row = await cursor.fetchone()
    if row is None:
        return

    meta = parse_metadata(row["metadata"])
    cleanup = meta.get("withdrawal_cleanup")
    if not isinstance(cleanup, dict):
        return

    has_inline = any(
        val is not None
        for val in (must_remove_checked, must_remove_note, must_keep_checked, must_keep_note)
    )

    checks = json.loads(json.dumps(cleanup.get("checks") or {}))
    now = _utc_now()
    if has_inline:
        for key, verified_val, note_val in (
            ("must_remove", must_remove_checked, must_remove_note),
            ("must_keep", must_keep_checked, must_keep_note),
        ):
            entry = checks.get(key)
            if not isinstance(entry, dict):
                entry = {"verified": False, "note": None, "verified_at": None}
                checks[key] = entry
            if verified_val is not None:
                entry["verified"] = bool(verified_val)
                entry["verified_at"] = now if entry["verified"] else None
            if note_val is not None:
                entry["note"] = note_val.strip() or None

    candidate = dict(cleanup)
    candidate["checks"] = checks
    missing = get_missing_checks_from_cleanup(candidate)
    if missing:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Cannot close withdrawal cleanup ticket #{ticket_id} until both "
                f"lists are checked. Missing checks: {', '.join(missing)}."
            ),
        )

    if has_inline:
        meta["withdrawal_cleanup"] = candidate
        await db.execute(
            "UPDATE tickets SET metadata = ?, updated_at = ? WHERE id = ?",
            (json.dumps(meta), now, ticket_id),
        )
        await log_activity(
            db,
            event_type="ticket.withdrawal_checks_updated",
            entity_type="ticket",
            entity_id=ticket_id,
            agent_id=None,
            project_id=row["project_id"],
            old_value=None,
            new_value=json.dumps(checks),
            summary=f"Withdrawal checks verified inline on close for ticket #{ticket_id}",
        )


async def get_ticket_withdrawal_info(
    db: aiosqlite.Connection,
    ticket_id: int,
) -> dict[str, Any]:
    """Return structured withdrawal and/or cleanup status for a ticket."""
    cursor = await db.execute(
        "SELECT id, title, status, parent_id, metadata FROM tickets WHERE id = ?",
        (ticket_id,),
    )
    row = await cursor.fetchone()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")

    ticket = dict(row)
    withdrawal = get_withdrawal_record(ticket.get("metadata"))
    cleanup = get_withdrawal_cleanup(ticket.get("metadata"))

    followup_summary = None
    if withdrawal and withdrawal.get("followup_ticket_id"):
        f_cur = await db.execute(
            "SELECT id, title, status, metadata FROM tickets WHERE id = ?",
            (withdrawal["followup_ticket_id"],),
        )
        f_row = await f_cur.fetchone()
        if f_row:
            f_cleanup = get_withdrawal_cleanup(f_row["metadata"])
            f_missing = (
                get_missing_checks_from_cleanup(f_cleanup) if f_cleanup else []
            )
            followup_summary = {
                "id": f_row["id"],
                "title": f_row["title"],
                "status": f_row["status"],
                "missing_checks": f_missing,
                "ready_to_close": len(f_missing) == 0,
            }

    source_summary = None
    missing_checks: list[str] = []
    ready_to_close = True
    if cleanup:
        missing_checks = get_missing_checks_from_cleanup(cleanup)
        ready_to_close = len(missing_checks) == 0
        src_id = cleanup.get("source_ticket_id")
        if src_id:
            s_cur = await db.execute(
                "SELECT id, title, status FROM tickets WHERE id = ?",
                (src_id,),
            )
            s_row = await s_cur.fetchone()
            if s_row:
                source_summary = dict(s_row)

    return {
        "ticket_id": ticket["id"],
        "title": ticket["title"],
        "status": ticket["status"],
        "is_withdrawn": withdrawal is not None,
        "is_cleanup_followup": cleanup is not None,
        "withdrawal": withdrawal,
        "followup_ticket": followup_summary,
        "withdrawal_cleanup": cleanup,
        "source_ticket": source_summary,
        "missing_checks": missing_checks,
        "ready_to_close": ready_to_close,
    }

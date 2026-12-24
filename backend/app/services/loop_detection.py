"""
Loop and step-budget detection for running agent sessions.

Every logged tool call is checked against the calls before it in the same
stream (one session, one ticket, one subagent):

  loop         the latest calls are the same action, or the same short cycle of
               actions, repeated LOOP_REPEAT_THRESHOLD times in a row
  step_budget  the stream has made more than AGENT_STEP_BUDGET calls

Alerts are advisory: they never change a ticket's status. See
docs/loop-detection.md.
"""

from __future__ import annotations

import logging
import os
from typing import Optional, Sequence

import aiosqlite

from app.services.activity_service import log_activity

logger = logging.getLogger("agent_board.loop_detection")

DEFAULT_REPEAT_THRESHOLD = 3
DEFAULT_STEP_BUDGET = 200

# Longest cycle looked for: edit -> test -> read, repeated, is a cycle of 3.
MAX_CYCLE = 3

# track_tools.sh cuts commands at this length, so a command this long may be
# only the shared start of two different ones.
COMMAND_LIMIT = 200


def _setting(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        logger.warning("%s=%r is not a whole number; using %d", name, raw, default)
        return default


def repeat_threshold() -> int:
    """Repeats that count as a loop. 0 turns loop detection off."""
    value = _setting("LOOP_REPEAT_THRESHOLD", DEFAULT_REPEAT_THRESHOLD)
    return 2 if value == 1 else value  # one call is not a repeat


def step_budget() -> int:
    """Calls allowed per stream. 0 turns the budget off."""
    return _setting("AGENT_STEP_BUDGET", DEFAULT_STEP_BUDGET)


def action_key(
    tool_name: str, command: Optional[str] = None, input_hash: Optional[str] = None
) -> Optional[str]:
    """Identify an action, or return None when there is too little to compare.

    A file path alone is not enough: three different edits to one file are
    normal work, so calls without a hash only count when the full command is
    known.
    """
    if input_hash:
        return f"{tool_name}#{input_hash}"
    if command and len(command) < COMMAND_LIMIT:
        return f"{tool_name}:{command}"
    return None


def find_cycle(keys: Sequence[Optional[str]], threshold: int) -> Optional[int]:
    """Return the length of the shortest cycle that ends *keys*, or None.

    *keys* is oldest first. Length 1 is the same action repeated.
    """
    if threshold < 2:
        return None
    for length in range(1, MAX_CYCLE + 1):
        tail = keys[-length * threshold:]
        if len(tail) < length * threshold or None in tail:
            continue
        if all(key == tail[i % length] for i, key in enumerate(tail)):
            return length
    return None


def _describe(row: aiosqlite.Row) -> str:
    target = " ".join((row["command"] or row["file_path"] or "").split())
    if len(target) > 80:
        target = target[:77] + "..."
    return f"{row['tool_name']} `{target}`" if target else row["tool_name"]


async def check_latest_step(
    db: aiosqlite.Connection,
    *,
    session_id: int,
    ticket_id: Optional[int],
    agent_id: Optional[int],
    project_id: Optional[int],
    source_agent_id: Optional[str],
) -> list[dict]:
    """Open, refresh or resolve alerts after one call was inserted.

    Runs in the caller's transaction and does not commit. Returns the alerts
    that were opened or resolved, for broadcasting after the commit.
    """
    stream = (session_id, ticket_id, source_agent_id)
    changes: list[dict] = []

    async def active_alert(kind: str):
        cursor = await db.execute(
            """SELECT id FROM session_alerts
               WHERE session_id = ? AND ticket_id IS ? AND source_agent_id IS ?
                 AND kind = ? AND resolved_at IS NULL""",
            (*stream, kind),
        )
        return await cursor.fetchone()

    async def open_alert(kind: str, steps: int, detail: str) -> None:
        cursor = await db.execute(
            """INSERT INTO session_alerts
                   (session_id, ticket_id, source_agent_id, agent_id, kind, steps, detail)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (*stream, agent_id, kind, steps, detail),
        )
        changes.append({"id": cursor.lastrowid, "ticket_id": ticket_id, "kind": kind, "state": "opened"})
        await log_activity(
            db,
            event_type=f"session.{kind}",
            entity_type="ticket" if ticket_id else "session",
            entity_id=ticket_id or session_id,
            agent_id=agent_id,
            project_id=project_id,
            old_value=None,
            new_value=str(steps),
            summary=detail,
        )

    threshold = repeat_threshold()
    if threshold:
        cursor = await db.execute(
            """SELECT tool_name, file_path, command, input_hash FROM tool_usage_log
               WHERE session_id = ? AND ticket_id IS ? AND source_agent_id IS ?
               ORDER BY id DESC LIMIT ?""",
            (*stream, MAX_CYCLE * threshold),
        )
        recent = list(await cursor.fetchall())[::-1]
        length = find_cycle(
            [action_key(r["tool_name"], r["command"], r["input_hash"]) for r in recent],
            threshold,
        )
        alert = await active_alert("loop")
        if length and alert:
            await db.execute(
                "UPDATE session_alerts SET steps = steps + 1, updated_at = datetime('now') WHERE id = ?",
                (alert["id"],),
            )
        elif length:
            cycle = " -> ".join(_describe(r) for r in recent[-length:])
            await open_alert("loop", length * threshold, f"Possible loop: {cycle}")
        elif alert:
            await db.execute(
                "UPDATE session_alerts SET resolved_at = datetime('now'), updated_at = datetime('now') WHERE id = ?",
                (alert["id"],),
            )
            changes.append({"id": alert["id"], "ticket_id": ticket_id, "kind": "loop", "state": "resolved"})

    budget = step_budget()
    if budget:
        cursor = await db.execute(
            """SELECT COUNT(*) AS steps FROM tool_usage_log
               WHERE session_id = ? AND ticket_id IS ? AND source_agent_id IS ?""",
            stream,
        )
        steps = (await cursor.fetchone())["steps"]
        if steps > budget:
            alert = await active_alert("step_budget")
            if alert:
                await db.execute(
                    "UPDATE session_alerts SET steps = ?, updated_at = datetime('now') WHERE id = ?",
                    (steps, alert["id"]),
                )
            else:
                await open_alert("step_budget", steps, f"Over the step budget of {budget} tool calls")

    return changes


async def list_alerts(
    db: aiosqlite.Connection,
    *,
    ticket_id: Optional[int] = None,
    include_past: bool = False,
    limit: int = 200,
) -> list[dict]:
    """List alerts, newest first.

    An alert is active while it is unresolved and its session is still running
    on the same ticket. That is worked out here instead of stored, because
    sessions are also closed outside the API (by the flush daemon).
    """
    active = "(sa.resolved_at IS NULL AND s.status = 'active' AND s.ticket_id IS sa.ticket_id)"
    conditions, params = [], []
    if not include_past:
        conditions.append(active)
    if ticket_id is not None:
        conditions.append("sa.ticket_id = ?")
        params.append(ticket_id)
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    cursor = await db.execute(
        f"""SELECT sa.id, sa.kind, sa.steps, sa.detail, sa.ticket_id, sa.agent_id,
                   sa.source_agent_id, sa.created_at, sa.updated_at, sa.resolved_at,
                   {active} AS is_active, s.session_id,
                   a.display_name AS agent_name, t.title AS ticket_title
            FROM session_alerts sa
            JOIN agent_sessions s ON s.id = sa.session_id
            LEFT JOIN agents a ON a.id = sa.agent_id
            LEFT JOIN tickets t ON t.id = sa.ticket_id
            {where}
            ORDER BY sa.id DESC LIMIT ?""",
        [*params, limit],
    )
    return [{**dict(r), "is_active": bool(r["is_active"])} for r in await cursor.fetchall()]

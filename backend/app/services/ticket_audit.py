"""
Agent Board — Ticket edit audit helpers.

Computes per-field diffs, attributes edits to the authenticated actor
(agent or human user), and formats activity_log entries into structured
history records with word-level diffs for text fields.
"""

from __future__ import annotations

import ast
import difflib
import json
import re
from typing import Any

# Fields on tickets that PUT /tickets/{id} can modify.
UPDATABLE_FIELDS: tuple[str, ...] = (
    "title",
    "description",
    "status",
    "priority",
    "assignee_id",
    "sprint_id",
    "parent_id",
    "tags",
    "metadata",
    "close_summary",
)

# Fields that benefit from inline word-level text diffs.
TEXT_DIFF_FIELDS: frozenset[str] = frozenset({"title", "description", "close_summary"})

_TOKEN_RE = re.compile(r"\s+|\w+|[^\w\s]+")

_STATUS_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "ticket.todo",
        "ticket.in_progress",
        "ticket.review",
        "ticket.done",
        "ticket.blocked",
        "ticket.cancelled",
    }
)


def resolve_actor(current: Any) -> dict[str, Any]:
    """Extract normalized actor info from the ``require_auth`` dependency result.

    ``require_auth`` returns:
      - a ``dict`` for human user sessions (keys: admin_id, username, role)
      - an ``aiosqlite.Row`` (or mapping-like row with ``id`` / ``name``) for agents
    """
    if current is None:
        return {
            "type": "system",
            "id": None,
            "name": "system",
            "agent_id": None,
        }

    if isinstance(current, dict) and "admin_id" in current:
        name = current.get("username") or f"user#{current['admin_id']}"
        return {
            "type": "user",
            "id": current.get("admin_id"),
            "name": name,
            "role": current.get("role"),
            "agent_id": None,
        }

    # Agent row (aiosqlite.Row or dict with agent columns)
    agent_id = current["id"]
    display_name = current["display_name"] if "display_name" in current.keys() else None
    slug = current["name"] if "name" in current.keys() else None
    name = display_name or slug or f"agent#{agent_id}"
    return {
        "type": "agent",
        "id": agent_id,
        "name": name,
        "slug": slug,
        "agent_id": agent_id,
    }


def compute_field_changes(
    before: dict[str, Any],
    candidate_updates: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Compare *candidate_updates* against *before* and return only changed fields.

    Returns:
        (changed_updates, old_values, new_values)
    """
    changed_updates: dict[str, Any] = {}
    old_values: dict[str, Any] = {}
    new_values: dict[str, Any] = {}

    for field, new_val in candidate_updates.items():
        old_val = before.get(field)
        if old_val != new_val:
            changed_updates[field] = new_val
            old_values[field] = old_val
            new_values[field] = new_val

    return changed_updates, old_values, new_values


def compute_text_diff(old_text: str | None, new_text: str | None) -> list[dict[str, str]]:
    """Compute a word/token-level diff between *old_text* and *new_text*.

    Returns a list of ``{"op": "equal" | "delete" | "insert", "text": "..."}``
    segments such that:
      - concatenating ``equal`` + ``delete`` texts reproduces ``old_text or ""``
      - concatenating ``equal`` + ``insert`` texts reproduces ``new_text or ""``
    """
    old_s = old_text or ""
    new_s = new_text or ""
    if not old_s and not new_s:
        return []
    if not old_s:
        return [{"op": "insert", "text": new_s}]
    if not new_s:
        return [{"op": "delete", "text": old_s}]

    old_tokens = _TOKEN_RE.findall(old_s)
    new_tokens = _TOKEN_RE.findall(new_s)

    matcher = difflib.SequenceMatcher(None, old_tokens, new_tokens, autojunk=False)
    segments: list[dict[str, str]] = []

    def _push(op: str, text: str) -> None:
        if not text:
            return
        if segments and segments[-1]["op"] == op:
            segments[-1]["text"] += text
        else:
            segments.append({"op": op, "text": text})

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            _push("equal", "".join(old_tokens[i1:i2]))
        elif tag == "delete":
            _push("delete", "".join(old_tokens[i1:i2]))
        elif tag == "insert":
            _push("insert", "".join(new_tokens[j1:j2]))
        elif tag == "replace":
            _push("delete", "".join(old_tokens[i1:i2]))
            _push("insert", "".join(new_tokens[j1:j2]))

    return segments


def _try_parse_mapping(raw: str | None) -> dict[str, Any] | None:
    """Parse a JSON object string (or legacy Python dict literal) into a dict."""
    if not raw or not isinstance(raw, str):
        return None
    stripped = raw.strip()
    if not stripped.startswith("{"):
        return None
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            return parsed
    except (json.JSONDecodeError, ValueError):
        pass
    try:
        parsed = ast.literal_eval(stripped)
        if isinstance(parsed, dict):
            return parsed
    except (ValueError, SyntaxError):
        pass
    return None


def collect_referenced_ids(rows: list[dict[str, Any]]) -> tuple[set[int], set[int]]:
    """Collect all integer ``assignee_id`` and ``sprint_id`` values in activity rows."""
    agent_ids: set[int] = set()
    sprint_ids: set[int] = set()

    for row in rows:
        for col in ("old_value", "new_value"):
            mapping = _try_parse_mapping(row.get(col))
            if not mapping:
                continue
            aid = mapping.get("assignee_id")
            if isinstance(aid, int) and not isinstance(aid, bool):
                agent_ids.add(aid)
            sid = mapping.get("sprint_id")
            if isinstance(sid, int) and not isinstance(sid, bool):
                sprint_ids.add(sid)

    return agent_ids, sprint_ids


def format_field_value(
    field: str,
    value: Any,
    agent_names: dict[int, str],
    sprint_names: dict[int, str],
) -> str:
    """Format a raw ticket field value for human-readable display."""
    if field == "assignee_id":
        if value is None:
            return "Unassigned"
        if isinstance(value, int):
            return agent_names.get(value, f"Agent #{value}")
        return str(value)

    if field == "sprint_id":
        if value is None:
            return "No sprint"
        if isinstance(value, int):
            return sprint_names.get(value, f"Sprint #{value}")
        return str(value)

    if field == "parent_id":
        if value is None:
            return "None"
        return f"#{value}"

    if value is None or value == "":
        return "(empty)"

    return str(value)


def build_history_entry(
    row: dict[str, Any],
    agent_names: dict[int, str],
    sprint_names: dict[int, str],
) -> dict[str, Any]:
    """Convert one ``activity_log`` row (joined with agent info) into a history record."""
    event_type = row.get("event_type", "")
    actor_name = row.get("actor_name") or row.get("agent_name")
    if row.get("agent_id") is not None:
        actor_type = "agent"
    elif actor_name:
        actor_type = "user"
    else:
        actor_type = "system"

    changes: list[dict[str, Any]] = []
    old_map = _try_parse_mapping(row.get("old_value"))
    new_map = _try_parse_mapping(row.get("new_value"))

    if event_type == "ticket.updated" and new_map is not None:
        if old_map is not None:
            # Modern structured edit record with both old and new values
            fields = list(dict.fromkeys([*old_map.keys(), *new_map.keys()]))
            for field in fields:
                old_val = old_map.get(field)
                new_val = new_map.get(field)
                diff = None
                if field in TEXT_DIFF_FIELDS:
                    diff = compute_text_diff(
                        None if old_val is None else str(old_val),
                        None if new_val is None else str(new_val),
                    )
                changes.append(
                    {
                        "field": field,
                        "old_value": old_val,
                        "new_value": new_val,
                        "old_display": format_field_value(field, old_val, agent_names, sprint_names),
                        "new_display": format_field_value(field, new_val, agent_names, sprint_names),
                        "old_recorded": True,
                        "diff": diff,
                    }
                )
        else:
            # Legacy ticket.updated row where only new_value was saved
            for field, new_val in new_map.items():
                changes.append(
                    {
                        "field": field,
                        "old_value": None,
                        "new_value": new_val,
                        "old_display": "(not recorded)",
                        "new_display": format_field_value(field, new_val, agent_names, sprint_names),
                        "old_recorded": False,
                        "diff": None,
                    }
                )
    elif event_type in _STATUS_EVENT_TYPES and (row.get("old_value") or row.get("new_value")):
        old_val = row.get("old_value")
        new_val = row.get("new_value")
        changes.append(
            {
                "field": "status",
                "old_value": old_val,
                "new_value": new_val,
                "old_display": format_field_value("status", old_val, agent_names, sprint_names),
                "new_display": format_field_value("status", new_val, agent_names, sprint_names),
                "old_recorded": old_val is not None,
                "diff": None,
            }
        )

    return {
        "id": row["id"],
        "event_type": event_type,
        "actor_name": actor_name,
        "actor_type": actor_type,
        "agent_id": row.get("agent_id"),
        "summary": row.get("summary"),
        "old_value": row.get("old_value"),
        "new_value": row.get("new_value"),
        "changes": changes,
        "created_at": row.get("created_at"),
    }

"""Ticket status state machine.

Single source of truth for which status changes are legal. Every code path
that changes ``tickets.status`` (lifecycle endpoints, PATCH, bulk update)
must go through :func:`check_transition`. See ``docs/ticket-lifecycle.md``.
"""

from __future__ import annotations

STATUSES: frozenset[str] = frozenset(
    {"todo", "in_progress", "review", "done", "blocked", "cancelled"}
)

TERMINAL: frozenset[str] = frozenset({"done", "cancelled"})

TRANSITIONS: dict[str, frozenset[str]] = {
    "todo":        frozenset({"in_progress", "cancelled"}),
    "in_progress": frozenset({"review", "done", "blocked", "todo", "cancelled"}),
    "blocked":     frozenset({"in_progress", "cancelled"}),
    "review":      frozenset({"done", "in_progress", "cancelled"}),
    "done":        frozenset(),
    "cancelled":   frozenset(),
}


def transition_error(current: str, target: str) -> str | None:
    """Return an error message if ``current -> target`` is illegal, else None.

    Setting a ticket to the status it already has is treated as a no-op and
    allowed (PATCH/bulk callers skip the write). Lifecycle endpoints such as
    ``POST /tickets/{id}/done`` reject self-transitions themselves.
    """
    if target not in STATUSES:
        return f"status must be one of {sorted(STATUSES)}"
    if current == target:
        return None
    allowed = TRANSITIONS.get(current, frozenset())
    if target not in allowed:
        return (
            f"Cannot transition from '{current}' to '{target}'. "
            f"Allowed transitions: {sorted(allowed) or 'none'}"
        )
    return None


def is_allowed(current: str, target: str) -> bool:
    return transition_error(current, target) is None

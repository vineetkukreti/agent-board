"""
Work out whether an agent session is still in contact.

``agent_sessions.status`` only records what an agent told us: it started, it
completed, or it failed. Silence is not an ending, so "lost contact" is worked
out when a session is read and never stored. That way the next event brings the
session back by itself, and a late end report is handled like any other.
"""

from __future__ import annotations

LOST_CONTACT = "lost_contact"

# How long an active session may be silent. Tool events arrive when a call
# finishes, so this has to be longer than the slowest build or test run.
LOST_CONTACT_AFTER_MINUTES = 60


def live_status_sql(table: str = "agent_sessions") -> str:
    """SQL expression for the status to show: the stored one, or ``lost_contact``."""
    return (
        f"CASE WHEN {table}.status = 'active' "
        f"AND COALESCE({table}.last_event_at, {table}.started_at) "
        f"< datetime('now', '-{LOST_CONTACT_AFTER_MINUTES} minutes') "
        f"THEN '{LOST_CONTACT}' ELSE {table}.status END"
    )

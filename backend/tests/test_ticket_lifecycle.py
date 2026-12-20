"""Ticket lifecycle state machine: legal paths, illegal transitions, side effects."""

import re
import sqlite3

import pytest

from app.routes.tickets import _TRANSITIONS, _TERMINAL_STATUSES

BASE = "/api/v1/tickets"

# Lifecycle endpoint -> target status
ENDPOINT_TARGET = {"start": "in_progress", "review": "review", "done": "done",
                   "unblock": "in_progress", "block": "blocked"}

# Shortest path of endpoint calls from 'todo' to reach each status.
PATH_TO = {
    "todo": [],
    "in_progress": ["start"],
    "blocked": ["start", "block"],
    "review": ["start", "review"],
    "done": ["start", "done"],
}


def _call(client, tid, action):
    kw = {"json": {"reason": "synthetic blocker"}} if action == "block" else {}
    return client.post(f"{BASE}/{tid}/{action}", **kw)


def _drive(client, tid, actions):
    for a in actions:
        r = _call(client, tid, a)
        assert r.status_code == 200, (a, r.text)


def _row(client, tid):
    con = sqlite3.connect(client.db_file)
    con.row_factory = sqlite3.Row
    try:
        return con.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()
    finally:
        con.close()


def test_transition_table_is_closed():
    statuses = set(_TRANSITIONS)
    for src, targets in _TRANSITIONS.items():
        assert targets <= statuses, f"{src} points at unknown status"
    assert _TERMINAL_STATUSES == {"done", "cancelled"}


def test_happy_path_with_review(client, make_ticket):
    tid = make_ticket()
    for action, expected in [("start", "in_progress"), ("review", "review"), ("done", "done")]:
        r = _call(client, tid, action)
        assert r.status_code == 200, r.text
        assert r.json()["status"] == expected


ALL_CASES = [
    (src, action)
    for src in PATH_TO
    for action in ENDPOINT_TARGET
]


@pytest.mark.parametrize("src,action", ALL_CASES)
def test_every_endpoint_from_every_state_matches_table(client, make_ticket, src, action):
    tid = make_ticket()
    _drive(client, tid, PATH_TO[src])
    assert _row(client, tid)["status"] == src

    target = ENDPOINT_TARGET[action]
    legal = target in _TRANSITIONS[src]
    # unblock is semantically only valid from 'blocked'; the table allows
    # in_progress from review/todo too, so we only assert table consistency.
    r = _call(client, tid, action)
    if legal:
        assert r.status_code == 200, r.text
        assert _row(client, tid)["status"] == target
    else:
        assert r.status_code == 422, r.text
        assert _row(client, tid)["status"] == src, "illegal transition mutated state"


@pytest.mark.parametrize("action", list(ENDPOINT_TARGET))
def test_done_is_terminal(client, make_ticket, action):
    tid = make_ticket()
    _drive(client, tid, PATH_TO["done"])
    assert _call(client, tid, action).status_code == 422
    assert _row(client, tid)["status"] == "done"


def test_cannot_skip_straight_to_done(client, make_ticket):
    """Guard against an agent 'claiming' completion without doing the work."""
    tid = make_ticket()
    r = _call(client, tid, "done")
    assert r.status_code == 422
    assert "Cannot transition from 'todo' to 'done'" in r.json()["detail"]


def test_unknown_ticket_returns_404(client):
    assert _call(client, 999999, "start").status_code == 404


def test_done_sets_real_closed_at_timestamp(client, make_ticket):
    tid = make_ticket()
    _drive(client, tid, ["start"])
    r = client.post(f"{BASE}/{tid}/done", params={"close_summary": "merged synthetic diff"})
    assert r.status_code == 200
    body = r.json()
    assert body["close_summary"] == "merged synthetic diff"
    # Regression: used to store the literal string "datetime('now')".
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", body["closed_at"]), body["closed_at"]


def test_block_records_blocker_and_unblock_resolves_it(client, make_ticket):
    tid = make_ticket()
    _drive(client, tid, ["start", "block"])
    active = client.get(f"{BASE}/{tid}/blockers").json()
    _drive(client, tid, ["unblock"])
    con = sqlite3.connect(client.db_file)
    rows = con.execute("SELECT status FROM blockers WHERE ticket_id=?", (tid,)).fetchall()
    con.close()
    assert active and rows == [("resolved",)]


def test_illegal_unblock_does_not_resolve_blockers(client, make_ticket):
    """Unblocking a done ticket must fail without touching its blocker history."""
    tid = make_ticket()
    _drive(client, tid, ["start", "block"])
    con = sqlite3.connect(client.db_file)
    # Force an active blocker to remain on a ticket that is no longer blocked.
    _drive(client, tid, ["unblock", "done"])
    con.execute("INSERT INTO blockers (ticket_id, reason) VALUES (?, 'late synthetic')", (tid,))
    con.commit()
    assert _call(client, tid, "unblock").status_code == 422
    left = con.execute(
        "SELECT COUNT(*) FROM blockers WHERE ticket_id=? AND status='active'", (tid,)
    ).fetchone()[0]
    con.close()
    assert left == 1


def test_transitions_are_audited(client, make_ticket):
    tid = make_ticket()
    _drive(client, tid, ["start", "review"])
    con = sqlite3.connect(client.db_file)
    events = con.execute(
        "SELECT event_type, old_value, new_value FROM activity_log "
        "WHERE entity_type='ticket' AND entity_id=? AND event_type LIKE 'ticket.%' "
        "AND old_value IS NOT NULL ORDER BY id",
        (tid,),
    ).fetchall()
    con.close()
    assert ("ticket.in_progress", "todo", "in_progress") in events
    assert ("ticket.review", "in_progress", "review") in events

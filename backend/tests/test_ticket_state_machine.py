"""Ticket lifecycle state machine: legal/illegal transitions and close bookkeeping."""
import sqlite3

import pytest

from app.routes.tickets import _TRANSITIONS

ACTIONS = {"in_progress": "start", "blocked": "block", "review": "review", "done": "done"}
# Shortest legal path from 'todo' to each state, expressed as action endpoints.
PATH_TO = {
    "todo": [],
    "in_progress": ["start"],
    "blocked": ["start", "block"],
    "review": ["start", "review"],
    "done": ["start", "done"],
}


def _create(client) -> int:
    r = client.post("/api/v1/tickets/", json={"title": "t", "project_id": 1})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _act(client, tid, action):
    body = {"reason": "synthetic blocker"} if action == "block" else None
    return client.post(f"/api/v1/tickets/{tid}/{action}", json=body)


def _status(db_path, tid):
    with sqlite3.connect(db_path) as c:
        return c.execute("SELECT status, closed_at FROM tickets WHERE id=?", (tid,)).fetchone()


CASES = [
    (src, dst, dst in _TRANSITIONS[src])
    for src in PATH_TO
    for dst in ACTIONS
    if not (src == "blocked" and dst == "in_progress")  # /start vs /unblock both target in_progress
]


@pytest.mark.parametrize("src,dst,allowed", CASES)
def test_transition_matrix(client, db_path, src, dst, allowed):
    tid = _create(client)
    for step in PATH_TO[src]:
        assert _act(client, tid, step).status_code == 200
    r = _act(client, tid, ACTIONS[dst])
    if allowed:
        assert r.status_code == 200, r.text
        assert _status(db_path, tid)[0] == dst
    else:
        assert r.status_code == 422
        assert _status(db_path, tid)[0] == src  # state unchanged on rejection


def test_terminal_states_have_no_exits():
    assert _TRANSITIONS["done"] == set()
    assert _TRANSITIONS["cancelled"] == set()


def test_cannot_skip_straight_to_done(client, db_path):
    """Guards against claiming completion without the ticket ever being worked."""
    tid = _create(client)
    assert _act(client, tid, "done").status_code == 422
    assert _status(db_path, tid) == ("todo", None)


def test_done_sets_real_closed_at_timestamp(client, db_path):
    tid = _create(client)
    _act(client, tid, "start")
    r = client.post(f"/api/v1/tickets/{tid}/done", params={"close_summary": "shipped"})
    assert r.status_code == 200
    status, closed_at = _status(db_path, tid)
    assert status == "done"
    # Regression: previously stored the literal string "datetime('now')".
    assert closed_at and closed_at[:2] == "20" and "datetime" not in closed_at
    assert r.json()["close_summary"] == "shipped"


def test_unblock_returns_to_in_progress(client, db_path):
    tid = _create(client)
    _act(client, tid, "start")
    assert _act(client, tid, "block").status_code == 200
    assert _act(client, tid, "unblock").status_code == 200
    assert _status(db_path, tid)[0] == "in_progress"


def test_unknown_ticket_404(client):
    assert _act(client, 9999, "start").status_code == 404

"""Ticket state machine: legal paths, illegal transitions, side effects."""
import re
import sqlite3

import pytest

from app.routes.tickets import _TRANSITIONS

ACTION_TARGET = {"start": "in_progress", "review": "review", "done": "done"}
STATUSES = list(_TRANSITIONS)


def _post(client, tid, action, **kw):
    return client.post(f"/api/v1/tickets/{tid}/{action}", **kw)


def _status(client, tid):
    return client.get(f"/api/v1/tickets/{tid}").json()["status"]


def test_terminal_states_have_no_exits():
    assert _TRANSITIONS["done"] == set()
    assert _TRANSITIONS["cancelled"] == set()


def test_all_targets_are_known_states():
    for targets in _TRANSITIONS.values():
        assert targets <= set(STATUSES)


def test_happy_path_todo_to_done(client, make_ticket):
    tid = make_ticket()
    for action, expected in [("start", "in_progress"), ("review", "review"), ("done", "done")]:
        r = _post(client, tid, action)
        assert r.status_code == 200, r.text
        assert r.json()["status"] == expected


@pytest.mark.parametrize("current", STATUSES)
@pytest.mark.parametrize("action", list(ACTION_TARGET))
def test_lifecycle_endpoints_enforce_table(client, make_ticket, current, action):
    tid = make_ticket(current)
    r = _post(client, tid, action)
    if ACTION_TARGET[action] in _TRANSITIONS[current]:
        assert r.status_code == 200, r.text
    else:
        assert r.status_code == 422
        assert _status(client, tid) == current  # unchanged


def test_cannot_mark_todo_done_directly(client, make_ticket):
    """Guard: an agent can't claim 'done' without starting the work."""
    tid = make_ticket()
    assert _post(client, tid, "done").status_code == 422


def test_done_sets_real_timestamp(client, make_ticket):
    tid = make_ticket("in_progress")
    r = _post(client, tid, "done", params={"close_summary": "merged"})
    body = r.json()
    assert body["close_summary"] == "merged"
    # Regression: closed_at used to be stored as the literal "datetime('now')".
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", body["closed_at"])


def test_block_and_unblock_manage_blockers(client, make_ticket, db_path):
    tid = make_ticket("in_progress")
    assert _post(client, tid, "block", json={"reason": "waiting"}).status_code == 200
    assert _status(client, tid) == "blocked"
    assert _post(client, tid, "unblock").status_code == 200
    assert _status(client, tid) == "in_progress"
    con = sqlite3.connect(db_path)
    rows = con.execute("SELECT status, resolved_at FROM blockers WHERE ticket_id=?", (tid,)).fetchall()
    assert rows and all(s == "resolved" and ra for s, ra in rows)


@pytest.mark.parametrize("current", ["todo", "in_progress", "review", "done", "cancelled"])
def test_unblock_requires_blocked_state(client, make_ticket, current):
    tid = make_ticket(current)
    assert _post(client, tid, "unblock").status_code == 422
    assert _status(client, tid) == current


def test_transition_logs_activity(client, make_ticket, db_path):
    tid = make_ticket()
    _post(client, tid, "start")
    con = sqlite3.connect(db_path)
    row = con.execute(
        "SELECT old_value, new_value FROM activity_log WHERE entity_id=? AND event_type='ticket.in_progress'",
        (tid,),
    ).fetchone()
    assert row == ("todo", "in_progress")


def test_unknown_ticket_404(client):
    assert _post(client, 999999, "start").status_code == 404
    assert _post(client, 999999, "unblock").status_code == 404

"""Ticket state machine: legal paths, illegal transitions, terminal states."""

import re
import sqlite3

import pytest

from app.routes.tickets import _TRANSITIONS

API = "/api/v1/tickets"
STATES = set(_TRANSITIONS)
ENDPOINT_FOR = {"in_progress": "start", "blocked": "block", "review": "review", "done": "done"}


def _new_ticket(client, status="todo"):
    r = client.post(f"{API}/", json={"title": "t", "project_id": 1, "status": status})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _act(client, tid, action):
    body = {"reason": "waiting"} if action == "block" else None
    return client.post(f"{API}/{tid}/{action}", json=body)


def test_transition_table_is_closed():
    for src, targets in _TRANSITIONS.items():
        assert targets <= STATES, f"{src} points at unknown states"
    assert _TRANSITIONS["done"] == set()
    assert _TRANSITIONS["cancelled"] == set()


def test_happy_path_todo_to_done(client):
    tid = _new_ticket(client)
    for action, expected in [("start", "in_progress"), ("block", "blocked"),
                             ("unblock", "in_progress"), ("review", "review"),
                             ("done", "done")]:
        r = _act(client, tid, action)
        assert r.status_code == 200, (action, r.text)
        assert r.json()["status"] == expected


@pytest.mark.parametrize("src", sorted(STATES))
@pytest.mark.parametrize("target", sorted(ENDPOINT_FOR))
def test_illegal_lifecycle_transitions_rejected(client, src, target):
    tid = _new_ticket(client, status=src)
    r = _act(client, tid, ENDPOINT_FOR[target])
    if target in _TRANSITIONS[src]:
        assert r.status_code == 200, r.text
    else:
        assert r.status_code == 422, (src, target, r.text)
        # state must be unchanged after a rejected transition
        assert client.get(f"{API}/{tid}").json()["status"] == src


def test_cannot_skip_straight_to_done_from_todo(client):
    """Guard against an agent 'claiming' done without doing the work."""
    tid = _new_ticket(client)
    assert _act(client, tid, "done").status_code == 422


def test_unblock_requires_blocked_ticket(client):
    tid = _new_ticket(client)
    assert _act(client, tid, "unblock").status_code == 422


def test_done_sets_real_closed_at_timestamp(client):
    tid = _new_ticket(client, status="review")
    r = client.post(f"{API}/{tid}/done")
    assert r.status_code == 200, r.text
    closed_at = r.json()["closed_at"]
    assert closed_at and re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$", closed_at), closed_at


def test_transition_writes_activity_log(client):
    tid = _new_ticket(client)
    _act(client, tid, "start")
    con = sqlite3.connect(client.db_file)
    rows = con.execute(
        "SELECT old_value, new_value FROM activity_log "
        "WHERE entity_type='ticket' AND entity_id=? AND event_type='ticket.in_progress'",
        (tid,),
    ).fetchall()
    con.close()
    assert rows == [("todo", "in_progress")]


def test_unknown_ticket_returns_404(client):
    assert _act(client, 99999, "start").status_code == 404

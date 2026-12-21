"""Ticket lifecycle state machine: legal/illegal transitions on every write path."""
import sqlite3

import pytest

from app.routes.tickets import _TRANSITIONS

BASE = "/api/v1/tickets"
STATES = ["todo", "in_progress", "review", "done", "blocked", "cancelled"]


def make(client, status="todo"):
    r = client.post(f"{BASE}/", json={"title": "t", "project_id": 1, "status": status})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def db_status(client, tid):
    con = sqlite3.connect(client.db_file)
    row = con.execute("SELECT status, closed_at FROM tickets WHERE id=?", (tid,)).fetchone()
    con.close()
    return row


def test_terminal_states_have_no_exits():
    assert _TRANSITIONS["done"] == set()
    assert _TRANSITIONS["cancelled"] == set()


def test_happy_path_via_lifecycle_endpoints(client):
    tid = make(client)
    for ep, expected in [("start", "in_progress"), ("review", "review"), ("done", "done")]:
        r = client.post(f"{BASE}/{tid}/{ep}")
        assert r.status_code == 200, r.text
        assert r.json()["status"] == expected


def test_done_sets_real_timestamp_not_literal(client):
    tid = make(client)
    client.post(f"{BASE}/{tid}/start")
    client.post(f"{BASE}/{tid}/done")
    status, closed_at = db_status(client, tid)
    assert status == "done"
    assert closed_at and "datetime" not in closed_at
    assert closed_at[:2] == "20"  # ISO-ish 'YYYY-MM-DD HH:MM:SS'


def test_cannot_skip_to_done_from_todo(client):
    tid = make(client)
    r = client.post(f"{BASE}/{tid}/done")
    assert r.status_code == 422
    assert db_status(client, tid)[0] == "todo"


@pytest.mark.parametrize("src", STATES)
@pytest.mark.parametrize("dst", STATES)
def test_put_enforces_transition_table(client, src, dst):
    tid = make(client, status=src)
    r = client.put(f"{BASE}/{tid}", json={"status": dst})
    if src == dst or dst in _TRANSITIONS[src]:
        assert r.status_code == 200, r.text
        assert db_status(client, tid)[0] == dst
    else:
        assert r.status_code == 422
        assert db_status(client, tid)[0] == src


def test_put_cannot_reopen_done_ticket(client):
    tid = make(client, status="done")
    r = client.put(f"{BASE}/{tid}", json={"status": "in_progress", "title": "x"})
    assert r.status_code == 422
    assert db_status(client, tid)[0] == "done"


def test_put_to_done_sets_closed_at(client):
    tid = make(client, status="review")
    assert client.put(f"{BASE}/{tid}", json={"status": "done"}).status_code == 200
    assert db_status(client, tid)[1] is not None


def test_bulk_status_is_all_or_nothing(client):
    ok = make(client, status="in_progress")
    bad = make(client, status="done")
    r = client.post(f"{BASE}/bulk/status", json={"ticket_ids": [ok, bad], "status": "review"})
    assert r.status_code == 422
    assert str(bad) in r.json()["detail"]
    assert db_status(client, ok)[0] == "in_progress"


def test_bulk_status_legal_batch(client):
    a, b = make(client, "in_progress"), make(client, "review")
    r = client.post(f"{BASE}/bulk/status", json={"ticket_ids": [a, b], "status": "done"})
    assert r.status_code == 200, r.text
    assert db_status(client, a)[0] == db_status(client, b)[0] == "done"
    assert db_status(client, a)[1] is not None


def test_bulk_status_unknown_ticket_404(client):
    a = make(client)
    r = client.post(f"{BASE}/bulk/status", json={"ticket_ids": [a, 9999], "status": "in_progress"})
    assert r.status_code == 404
    assert db_status(client, a)[0] == "todo"

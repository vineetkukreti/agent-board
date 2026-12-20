"""Ticket lifecycle state machine (see docs/ticket-lifecycle.md)."""
import re

import pytest

from app.routes.tickets import _TRANSITIONS

# lifecycle endpoint -> target status
ENDPOINTS = {"start": "in_progress", "review": "review", "done": "done",
             "block": "blocked", "unblock": "in_progress"}
STATUSES = list(_TRANSITIONS)


def _call(client, tid, action):
    if action == "block":
        return client.post(f"/tickets/{tid}/block", json={"reason": "waiting"})
    return client.post(f"/tickets/{tid}/{action}")


def _expected_ok(current, action):
    if action == "unblock":
        return current == "blocked"
    return ENDPOINTS[action] in _TRANSITIONS[current]


@pytest.mark.parametrize("current", STATUSES)
@pytest.mark.parametrize("action", list(ENDPOINTS))
def test_every_transition_matches_table(client, make_ticket, current, action):
    tid = make_ticket(current)
    r = _call(client, tid, action)
    after = client.get(f"/tickets/{tid}").json()["status"]
    if _expected_ok(current, action):
        assert r.status_code == 200, r.text
        assert after == ENDPOINTS[action]
    else:
        assert r.status_code == 422, r.text
        assert after == current  # illegal transition leaves state untouched


def test_terminal_states_have_no_exits():
    assert _TRANSITIONS["done"] == set()
    assert _TRANSITIONS["cancelled"] == set()


def test_cannot_skip_to_done_from_todo(client, make_ticket):
    # Reward-hacking guard: a ticket can't be closed without ever being worked.
    tid = make_ticket("todo")
    assert client.post(f"/tickets/{tid}/done").status_code == 422


def test_done_sets_real_closed_at_timestamp(client, make_ticket):
    tid = make_ticket("todo")
    client.post(f"/tickets/{tid}/start")
    r = client.post(f"/tickets/{tid}/done", params={"close_summary": "merged"})
    assert r.status_code == 200
    body = r.json()
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", body["closed_at"]), body
    assert body["close_summary"] == "merged"


def test_block_then_unblock_resolves_blockers(client, make_ticket):
    tid = make_ticket("in_progress")
    client.post(f"/tickets/{tid}/block", json={"reason": "needs API key"})
    assert client.post(f"/tickets/{tid}/unblock").status_code == 200
    blockers = client.get(f"/tickets/{tid}/blockers").json()["data"]
    assert len(blockers) == 1
    assert all(b["status"] == "resolved" for b in blockers)


def test_illegal_unblock_does_not_resolve_blockers(client, make_ticket):
    tid = make_ticket("in_progress")
    client.post(f"/tickets/{tid}/blockers", json={"reason": "external dep"})
    assert client.post(f"/tickets/{tid}/unblock").status_code == 422
    blockers = client.get(f"/tickets/{tid}/blockers").json()["data"]
    assert [b["status"] for b in blockers] == ["active"]


def test_unknown_ticket_returns_404(client):
    assert client.post("/tickets/9999/start").status_code == 404
    assert client.post("/tickets/9999/unblock").status_code == 404

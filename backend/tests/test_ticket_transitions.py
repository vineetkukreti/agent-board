"""
The ticket state machine must hold on every path that can change a status,
not only on the dedicated lifecycle endpoints.
"""

from __future__ import annotations

import asyncio
import re

import pytest

from app import database
from app.services import ticket_service

STATUSES = ("todo", "in_progress", "review", "done", "blocked", "cancelled")

# Written out independently of the implementation on purpose: a change to the
# state machine should have to be made in both places.
ALLOWED = {
    ("todo", "in_progress"),
    ("todo", "cancelled"),
    ("in_progress", "review"),
    ("in_progress", "done"),
    ("in_progress", "blocked"),
    ("in_progress", "todo"),
    ("in_progress", "cancelled"),
    ("blocked", "in_progress"),
    ("blocked", "cancelled"),
    ("review", "done"),
    ("review", "in_progress"),
    ("review", "cancelled"),
}
CHANGES = [(a, b) for a in STATUSES for b in STATUSES if a != b]
TIMESTAMP = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$")


def via_put(client, ticket_id, target):
    return client.put(f"/api/v1/tickets/{ticket_id}", json={"status": target})


def via_bulk(client, ticket_id, target):
    return client.post(
        "/api/v1/tickets/bulk/status", json={"ticket_ids": [ticket_id], "status": target}
    )


def via_lifecycle(client, ticket_id, target):
    action, body = {
        "in_progress": ("start", None),
        "review": ("review", None),
        "done": ("done", None),
        "blocked": ("block", {"reason": "waiting"}),
    }[target]
    return client.post(f"/api/v1/tickets/{ticket_id}/{action}", json=body)


CASES = [
    pytest.param(route, a, b, id=f"{route.__name__}-{a}-{b}")
    for route in (via_put, via_bulk, via_lifecycle)
    for a, b in CHANGES
    if not (route is via_lifecycle and b in ("todo", "cancelled"))  # no endpoint
]


@pytest.mark.parametrize("route, current, target", CASES)
def test_every_route_enforces_the_state_machine(client, board, route, current, target):
    ticket_id = board.add_ticket(current)

    response = route(client, ticket_id, target)

    ticket = board.ticket(ticket_id)
    if (current, target) in ALLOWED:
        assert response.status_code == 200, response.text
        assert ticket["status"] == target
        events = [(e["event_type"], e["old_value"], e["new_value"]) for e in board.events(ticket_id)]
        assert events == [(f"ticket.{target}", current, target)]
        if target == "done":
            assert TIMESTAMP.match(ticket["closed_at"] or "")
        else:
            assert ticket["closed_at"] is None
    else:
        assert response.status_code == 422
        # The UI passes `detail` straight to a toast, so it must be a string.
        assert isinstance(response.json()["detail"], str)
        assert ticket["status"] == current
        assert board.events(ticket_id) == []


# --- PUT -------------------------------------------------------------------


@pytest.mark.parametrize("current", STATUSES)
def test_put_with_unchanged_status_still_edits_other_fields(client, board, current):
    """The UI edit form always sends `status`, even for closed tickets."""
    ticket_id = board.add_ticket(current)

    response = client.put(
        f"/api/v1/tickets/{ticket_id}", json={"status": current, "title": "Renamed"}
    )

    assert response.status_code == 200
    assert response.json()["title"] == "Renamed"
    assert [e["event_type"] for e in board.events(ticket_id)] == ["ticket.updated"]


def test_put_with_only_an_unchanged_status_is_a_no_op(client, board):
    ticket_id = board.add_ticket("review")
    response = via_put(client, ticket_id, "review")
    assert response.status_code == 200
    assert response.json()["status"] == "review"
    assert board.events(ticket_id) == []


def test_put_rejects_the_whole_edit_when_the_status_change_is_illegal(client, board):
    ticket_id = board.add_ticket("done")
    response = client.put(
        f"/api/v1/tickets/{ticket_id}", json={"status": "todo", "title": "Renamed"}
    )
    assert response.status_code == 422
    assert board.ticket(ticket_id)["title"] == "A ticket"


def test_put_rolls_back_the_status_when_another_field_is_invalid(client, board):
    ticket_id = board.add_ticket("todo")
    response = client.put(
        f"/api/v1/tickets/{ticket_id}", json={"status": "in_progress", "priority": "p9"}
    )
    assert response.status_code == 422
    assert board.ticket(ticket_id)["status"] == "todo"


@pytest.mark.parametrize("route", [via_put, via_bulk])
def test_unknown_status_is_rejected(client, board, route):
    ticket_id = board.add_ticket("todo")
    assert route(client, ticket_id, "finished").status_code == 422
    assert board.ticket(ticket_id)["status"] == "todo"


# --- Bulk ------------------------------------------------------------------


def test_bulk_is_all_or_nothing_and_names_the_offenders(client, board):
    movable, closed = board.add_ticket("in_progress"), board.add_ticket("cancelled")

    response = client.post(
        "/api/v1/tickets/bulk/status", json={"ticket_ids": [movable, closed], "status": "done"}
    )

    assert response.status_code == 422
    assert f"#{closed}" in response.json()["detail"]
    assert f"#{movable}" not in response.json()["detail"]
    assert board.ticket(movable)["status"] == "in_progress"


def test_bulk_counts_only_tickets_that_changed(client, board):
    moved, already = board.add_ticket("in_progress"), board.add_ticket("done")
    response = client.post(
        "/api/v1/tickets/bulk/status",
        json={"ticket_ids": [moved, moved, already], "status": "done"},
    )
    assert response.status_code == 200
    assert response.json() == {"updated": 1, "status": "done", "unchanged": [already]}


def test_bulk_reports_missing_tickets(client, board):
    ticket_id = board.add_ticket("todo")
    response = client.post(
        "/api/v1/tickets/bulk/status",
        json={"ticket_ids": [ticket_id, 999], "status": "in_progress"},
    )
    assert response.status_code == 404
    assert "#999" in response.json()["detail"]
    assert board.ticket(ticket_id)["status"] == "todo"


# --- Lifecycle endpoints ---------------------------------------------------


def test_done_stores_the_summary(client, board):
    ticket_id = board.add_ticket("review")
    response = client.post(
        f"/api/v1/tickets/{ticket_id}/done", params={"close_summary": "Shipped"}
    )
    assert response.status_code == 200
    assert board.ticket(ticket_id)["close_summary"] == "Shipped"


def test_block_and_unblock_keep_the_blocker_record_in_step(client, board):
    ticket_id = board.add_ticket("in_progress")

    client.post(f"/api/v1/tickets/{ticket_id}/block", json={"reason": "No key"})
    assert [b["status"] for b in board.rows("SELECT * FROM blockers")] == ["active"]

    assert client.post(f"/api/v1/tickets/{ticket_id}/unblock").status_code == 200
    assert [b["status"] for b in board.rows("SELECT * FROM blockers")] == ["resolved"]
    assert board.ticket(ticket_id)["status"] == "in_progress"


def test_block_with_an_unknown_blocker_leaves_the_ticket_unblocked(client, board):
    ticket_id = board.add_ticket("in_progress")
    response = client.post(
        f"/api/v1/tickets/{ticket_id}/block",
        json={"reason": "Waiting", "blocked_by_ticket_id": 999},
    )
    assert response.status_code == 404
    assert board.ticket(ticket_id)["status"] == "in_progress"
    assert board.rows("SELECT * FROM blockers") == []


def test_failed_unblock_does_not_resolve_blockers(client, board):
    ticket_id = board.add_ticket("cancelled")
    board.execute("INSERT INTO blockers (ticket_id, reason) VALUES (?, 'x')", (ticket_id,))
    assert client.post(f"/api/v1/tickets/{ticket_id}/unblock").status_code == 422
    assert [b["status"] for b in board.rows("SELECT * FROM blockers")] == ["active"]


def test_unknown_ticket_is_404(client, board):
    assert via_put(client, 999, "done").status_code == 404
    assert via_lifecycle(client, 999, "done").status_code == 404


# --- System-driven closes --------------------------------------------------


def end_session(client, board, ticket_id):
    board.execute(
        "INSERT INTO agent_sessions (session_id, agent_id, ticket_id, project_id, status) "
        "VALUES ('s1', 1, ?, 1, 'active')",
        (ticket_id,),
    )
    response = client.post(
        "/api/v1/tracking/sessions/s1/end", json={"status": "completed", "summary": "All done"}
    )
    assert response.status_code == 200, response.text


def merge_pr(client, board, ticket_id):
    response = client.post(
        "/api/v1/webhooks/github",
        headers={"X-GitHub-Event": "pull_request"},
        json={
            "action": "closed",
            "pull_request": {
                "number": 7,
                "title": f"Fix #{ticket_id}",
                "html_url": "https://example.test/pr/7",
                "merged": True,
                "head": {"ref": "fix"},
            },
            "repository": {"full_name": "o/r"},
        },
    )
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("close", [end_session, merge_pr])
@pytest.mark.parametrize("current", ["todo", "in_progress", "review", "blocked"])
def test_system_events_close_any_open_ticket(client, board, close, current):
    """A merged PR or finished session is evidence of completion, so it may skip steps."""
    ticket_id = board.add_ticket(current)
    close(client, board, ticket_id)

    ticket = board.ticket(ticket_id)
    assert ticket["status"] == "done"
    assert TIMESTAMP.match(ticket["closed_at"])
    done = [e for e in board.events(ticket_id) if e["event_type"] == "ticket.done"]
    assert [(e["old_value"], e["new_value"]) for e in done] == [(current, "done")]


@pytest.mark.parametrize("close", [end_session, merge_pr])
@pytest.mark.parametrize("current", ["done", "cancelled"])
def test_system_events_never_touch_a_closed_ticket(client, board, close, current):
    ticket_id = board.add_ticket(
        current, close_summary="Original", closed_at="2026-01-01 00:00:00"
    )
    close(client, board, ticket_id)

    ticket = board.ticket(ticket_id)
    assert ticket["status"] == current
    assert ticket["close_summary"] == "Original"
    assert ticket["closed_at"] == "2026-01-01 00:00:00"
    assert not [e for e in board.events(ticket_id) if e["event_type"] == "ticket.done"]


def test_merge_comment_does_not_claim_a_cancelled_ticket_was_closed(client, board):
    ticket_id = board.add_ticket("cancelled")
    merge_pr(client, board, ticket_id)
    (comment,) = board.rows("SELECT body FROM comments WHERE ticket_id = ?", (ticket_id,))
    assert "moved to **done**" not in comment["body"]
    assert "cancelled" in comment["body"]


# --- Concurrent writers ----------------------------------------------------


@pytest.mark.parametrize("route", [via_put, via_bulk, via_lifecycle])
def test_losing_a_race_returns_409_and_keeps_the_winners_status(client, board, monkeypatch, route):
    """Another writer cancels the ticket between our status check and our write."""
    ticket_id = board.add_ticket("in_progress")
    real_validate = ticket_service.validate_transition

    def validate_then_lose_the_race(current, target):
        real_validate(current, target)
        board.execute("UPDATE tickets SET status = 'cancelled' WHERE id = ?", (ticket_id,))

    monkeypatch.setattr(ticket_service, "validate_transition", validate_then_lose_the_race)

    assert route(client, ticket_id, "done").status_code == 409
    assert board.ticket(ticket_id)["status"] == "cancelled"
    assert board.ticket(ticket_id)["closed_at"] is None
    assert board.events(ticket_id) == []


# --- Repair of rows written by the old /done endpoint ----------------------


def test_startup_repairs_literal_closed_at_values(client, board):
    bad = "datetime('now')"
    logged = board.add_ticket("done", closed_at=bad, updated_at="2026-03-03 00:00:00")
    unlogged = board.add_ticket("done", closed_at=bad, updated_at="2026-02-02 00:00:00")
    healthy = board.add_ticket("done", closed_at="2026-01-01 00:00:00")
    board.execute(
        "INSERT INTO activity_log (event_type, entity_type, entity_id, created_at) "
        "VALUES ('ticket.done', 'ticket', ?, '2026-03-01 00:00:00')",
        (logged,),
    )

    asyncio.run(database.init_db())

    assert board.ticket(logged)["closed_at"] == "2026-03-01 00:00:00"
    assert board.ticket(unlogged)["closed_at"] == "2026-02-02 00:00:00"
    assert board.ticket(healthy)["closed_at"] == "2026-01-01 00:00:00"

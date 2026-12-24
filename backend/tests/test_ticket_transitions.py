"""Every endpoint that can change a ticket's status must obey one state machine."""

from __future__ import annotations

import re
from datetime import datetime

import pytest

# Written out rather than imported, so an accidental edit to the table fails here.
ALLOWED = {
    "todo": {"in_progress", "cancelled"},
    "in_progress": {"review", "done", "blocked", "todo", "cancelled"},
    "blocked": {"in_progress", "cancelled"},
    "review": {"done", "in_progress", "cancelled"},
    "done": set(),
    "cancelled": set(),
}
PAIRS = [(a, b) for a in ALLOWED for b in ALLOWED if a != b]
LEGAL = [(a, b) for a, b in PAIRS if b in ALLOWED[a]]
ILLEGAL = [(a, b) for a, b in PAIRS if b not in ALLOWED[a]]

LIFECYCLE = {
    "start": ("in_progress", {}),
    "block": ("blocked", {"reason": "waiting"}),
    "unblock": ("in_progress", {}),
    "review": ("review", {}),
    "done": ("done", {}),
}


def via_put(board, ticket_id, target):
    return board.put(f"/tickets/{ticket_id}", {"status": target})


def via_bulk(board, ticket_id, target):
    return board.post("/tickets/bulk/status", {"ticket_ids": [ticket_id], "status": target})


GENERIC = pytest.mark.parametrize("change", [via_put, via_bulk])


def assert_timestamp(value):
    datetime.strptime(value, "%Y-%m-%d %H:%M:%S")


# --- The table, on every endpoint --------------------------------------------


@GENERIC
@pytest.mark.parametrize("current,target", ILLEGAL)
def test_generic_endpoints_reject_illegal_transitions(board, change, current, target):
    tid = board.add_ticket(current)
    before = board.ticket(tid)

    response = change(board, tid, target)

    assert response.status_code == 422
    assert isinstance(response.json()["detail"], str)  # the UI renders it directly
    assert board.ticket(tid) == before
    assert board.activity(tid) == []


@GENERIC
@pytest.mark.parametrize("current,target", LEGAL)
def test_generic_endpoints_apply_and_audit_legal_transitions(board, change, current, target):
    tid = board.add_ticket(current)

    assert change(board, tid, target).status_code == 200

    assert board.ticket(tid)["status"] == target
    [event] = board.activity(tid)
    assert event["event_type"] == f"ticket.{target}"
    assert (event["old_value"], event["new_value"]) == (current, target)
    assert event["agent_id"] == board.agent_id


@pytest.mark.parametrize("current", ALLOWED)
@pytest.mark.parametrize("action", LIFECYCLE)
def test_lifecycle_endpoints_follow_the_table(board, action, current):
    target, body = LIFECYCLE[action]
    tid = board.add_ticket(current)
    legal = target in ALLOWED[current]

    response = board.post(f"/tickets/{tid}/{action}", body)

    assert response.status_code == (200 if legal else 422)
    assert board.ticket(tid)["status"] == (target if legal else current)


# --- closed_at ----------------------------------------------------------------


def test_every_route_to_done_records_a_real_closed_at(board):
    def via_lifecycle(board, tid, _):
        return board.post(f"/tickets/{tid}/done", params={"close_summary": "shipped"})

    for change in (via_put, via_bulk, via_lifecycle):
        tid = board.add_ticket("in_progress")
        assert change(board, tid, "done").status_code == 200
        assert_timestamp(board.ticket(tid)["closed_at"])
    assert board.ticket(tid)["close_summary"] == "shipped"


def test_startup_repairs_literal_closed_at(board):
    """Old versions of /done stored the text "datetime('now')" as the timestamp."""
    from app.database import init_db

    logged = board.add_ticket("done", closed_at="datetime('now')")
    unlogged = board.add_ticket(
        "done", closed_at="datetime('now')", updated_at="2026-02-02 00:00:00"
    )
    healthy = board.add_ticket("done", closed_at="2026-03-03 00:00:00")
    board.sql(
        "INSERT INTO activity_log (event_type, entity_type, entity_id, created_at) "
        "VALUES ('ticket.done', 'ticket', ?, '2026-01-01 00:00:00')",
        logged,
    )

    board.client.portal.call(init_db)

    assert board.ticket(logged)["closed_at"] == "2026-01-01 00:00:00"
    assert board.ticket(unlogged)["closed_at"] == "2026-02-02 00:00:00"
    assert board.ticket(healthy)["closed_at"] == "2026-03-03 00:00:00"


# --- PUT ----------------------------------------------------------------------


def test_put_with_unchanged_status_still_edits_a_closed_ticket(board):
    """The edit dialog always sends the current status along with the other fields."""
    tid = board.add_ticket("done", closed_at="2026-01-01 00:00:00")

    response = board.put(f"/tickets/{tid}", {"title": "Renamed", "status": "done"})

    assert response.status_code == 200
    ticket = board.ticket(tid)
    assert (ticket["title"], ticket["closed_at"]) == ("Renamed", "2026-01-01 00:00:00")
    assert [e["event_type"] for e in board.activity(tid)] == ["ticket.updated"]


def test_put_with_illegal_status_discards_the_other_fields(board):
    tid = board.add_ticket("done")
    assert board.put(f"/tickets/{tid}", {"title": "New", "status": "todo"}).status_code == 422
    assert board.ticket(tid)["title"] == "T"


def test_put_changes_status_and_fields_together(board):
    tid = board.add_ticket("in_progress")
    response = board.put(f"/tickets/{tid}", {"title": "New", "status": "review"})
    assert (response.json()["title"], response.json()["status"]) == ("New", "review")


# --- Bulk ---------------------------------------------------------------------


def test_bulk_status_is_all_or_nothing(board):
    ok, closed = board.add_ticket("in_progress"), board.add_ticket("cancelled")

    response = board.post("/tickets/bulk/status", {"ticket_ids": [ok, closed], "status": "done"})

    assert response.status_code == 422
    assert re.search(rf"#{closed}\b", response.json()["detail"])
    assert not re.search(rf"#{ok}\b", response.json()["detail"])
    assert board.ticket(ok)["status"] == "in_progress"


def test_bulk_status_rejects_unknown_ids(board):
    tid = board.add_ticket("in_progress")
    response = board.post("/tickets/bulk/status", {"ticket_ids": [tid, 9999], "status": "done"})
    assert response.status_code == 404
    assert "9999" in response.json()["detail"]
    assert board.ticket(tid)["status"] == "in_progress"


def test_bulk_status_counts_only_tickets_that_moved(board):
    moved, already = board.add_ticket("in_progress"), board.add_ticket("done")
    response = board.post(
        "/tickets/bulk/status", {"ticket_ids": [moved, moved, already], "status": "done"}
    )
    assert response.json() == {"updated": 1, "status": "done"}
    assert len(board.activity(moved)) == 1
    assert board.activity(already) == []


# --- Blockers -----------------------------------------------------------------


@pytest.mark.parametrize("target", ["in_progress", "cancelled"])
def test_leaving_blocked_resolves_active_blockers(board, target):
    tid = board.add_ticket("in_progress")
    assert board.post(f"/tickets/{tid}/block", {"reason": "waiting"}).status_code == 200

    assert via_put(board, tid, target).status_code == 200

    [blocker] = board.sql("SELECT * FROM blockers WHERE ticket_id = ?", tid)
    assert blocker["status"] == "resolved"
    assert_timestamp(blocker["resolved_at"])


def test_failed_block_does_not_leave_ticket_blocked(board):
    tid = board.add_ticket("in_progress")
    response = board.post(
        f"/tickets/{tid}/block", {"reason": "x", "blocked_by_ticket_id": 9999}
    )
    assert response.status_code == 422
    assert board.ticket(tid)["status"] == "in_progress"
    assert board.sql("SELECT * FROM blockers") == []


# --- Concurrency --------------------------------------------------------------


def test_status_changed_by_another_writer_returns_409(board, monkeypatch):
    """A second agent closes the ticket between our read and our write."""
    from app.services import ticket_service

    tid = board.add_ticket("in_progress")
    check = ticket_service.is_allowed

    def check_then_lose_the_race(current, target):
        result = check(current, target)
        board.sql("UPDATE tickets SET status = 'done' WHERE id = ?", tid)
        return result

    monkeypatch.setattr(ticket_service, "is_allowed", check_then_lose_the_race)

    assert board.post(f"/tickets/{tid}/review").status_code == 409
    assert board.ticket(tid)["status"] == "done"
    assert board.activity(tid) == []


# --- Automation: session end and merged PRs -----------------------------------


def end_session(board, ticket_id, **body):
    board.sql(
        "INSERT INTO agent_sessions (session_id, agent_id, ticket_id, project_id, started_at) "
        "VALUES ('s1', ?, ?, ?, '2026-01-01 00:00:00')",
        board.agent_id, ticket_id, board.project_id,
    )
    return board.post("/tracking/sessions/s1/end", {"status": "completed", **body})


def merge_pr(board, ticket_id):
    return board.post(
        "/webhooks/github",
        {
            "action": "closed",
            "pull_request": {"number": 7, "title": f"Fix #{ticket_id}", "merged": True},
        },
        headers={"X-GitHub-Event": "pull_request"},
    )


AUTOMATION = pytest.mark.parametrize("automate", [end_session, merge_pr])


@AUTOMATION
@pytest.mark.parametrize("current", ["todo", "in_progress", "blocked", "review"])
def test_automation_closes_any_open_ticket(board, automate, current):
    tid = board.add_ticket(current)

    assert automate(board, tid).status_code == 200

    ticket = board.ticket(tid)
    assert ticket["status"] == "done"
    assert_timestamp(ticket["closed_at"])
    done = [e for e in board.activity(tid) if e["event_type"] == "ticket.done"]
    assert [e["old_value"] for e in done] == [current]


@AUTOMATION
@pytest.mark.parametrize("current", ["done", "cancelled"])
def test_automation_leaves_closed_tickets_alone(board, automate, current):
    tid = board.add_ticket(current, closed_at="2026-01-01 00:00:00", close_summary="original")

    assert automate(board, tid).status_code == 200

    ticket = board.ticket(tid)
    assert ticket["status"] == current
    assert ticket["closed_at"] == "2026-01-01 00:00:00"
    assert ticket["close_summary"] == "original"
    assert not any("moved to **done**" in (e["new_value"] or "") for e in board.activity(tid))


def test_session_end_records_summary_and_completes_sprint(board):
    sprint_id = board.sql(
        "INSERT INTO sprints (name, project_id, status) VALUES ('S', ?, 'active') RETURNING id",
        board.project_id,
    )[0]["id"]
    tid = board.add_ticket("in_progress", sprint_id=sprint_id)

    assert end_session(board, tid, summary="All fixed").status_code == 200

    assert board.ticket(tid)["close_summary"] == "All fixed"
    assert board.sql("SELECT status FROM sprints")[0]["status"] == "completed"

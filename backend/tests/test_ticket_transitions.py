"""The ticket state machine must hold on every endpoint that can change status.

The transition table is written out here rather than imported, so loosening the
one in the app fails these tests.
"""

from __future__ import annotations

import asyncio
import re
from itertools import product

import pytest
from fastapi import HTTPException

from app import database
from app.services.ticket_service import change_status

STATUSES = ["todo", "in_progress", "blocked", "review", "done", "cancelled"]
ALLOWED = {
    ("todo", "in_progress"), ("todo", "cancelled"),
    ("in_progress", "review"), ("in_progress", "done"), ("in_progress", "blocked"),
    ("in_progress", "todo"), ("in_progress", "cancelled"),
    ("blocked", "in_progress"), ("blocked", "cancelled"),
    ("review", "done"), ("review", "in_progress"), ("review", "cancelled"),
}
CHANGES = [(a, b) for a, b in product(STATUSES, STATUSES) if a != b]
TIMESTAMP = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d")

LIFECYCLE = {
    "start": "in_progress",
    "block": "blocked",
    "unblock": "in_progress",
    "review": "review",
    "done": "done",
}


def put_status(client, tid, target):
    return client.put(f"/api/v1/tickets/{tid}", json={"status": target})


def bulk_status(client, tids, target):
    return client.post("/api/v1/tickets/bulk/status", json={"ticket_ids": tids, "status": target})


def events(board, tid):
    return board.rows(
        "SELECT event_type, old_value, new_value FROM activity_log "
        "WHERE entity_type = 'ticket' AND entity_id = ? ORDER BY id", tid
    )


# --- the table, on every endpoint -------------------------------------------


@pytest.mark.parametrize("via", ["put", "bulk"])
@pytest.mark.parametrize("current,target", CHANGES)
def test_generic_endpoints_enforce_table(client, board, via, current, target):
    tid = board.add_ticket(current)
    res = put_status(client, tid, target) if via == "put" else bulk_status(client, [tid], target)

    if (current, target) in ALLOWED:
        assert res.status_code == 200
        assert board.ticket(tid)["status"] == target
        assert events(board, tid) == [
            {"event_type": f"ticket.{target}", "old_value": current, "new_value": target}
        ]
    else:
        assert res.status_code == 422
        assert isinstance(res.json()["detail"], str)  # the UI shows it in a toast
        assert board.ticket(tid)["status"] == current
        assert events(board, tid) == []


@pytest.mark.parametrize("action,current", list(product(LIFECYCLE, STATUSES)))
def test_lifecycle_endpoints_enforce_table(client, board, action, current):
    tid = board.add_ticket(current)
    body = {"reason": "waiting"} if action == "block" else {}
    res = client.post(f"/api/v1/tickets/{tid}/{action}", json=body)

    legal = (current, LIFECYCLE[action]) in ALLOWED
    assert res.status_code == (200 if legal else 422)
    assert board.ticket(tid)["status"] == (LIFECYCLE[action] if legal else current)


# --- PUT --------------------------------------------------------------------


def test_put_with_unchanged_status_still_edits_a_closed_ticket(client, board):
    # The edit dialog always sends the current status along with other fields.
    tid = board.add_ticket("done", closed_at="2026-01-01 00:00:00")
    res = client.put(f"/api/v1/tickets/{tid}", json={"status": "done", "title": "New"})
    assert res.status_code == 200
    assert board.ticket(tid)["title"] == "New"
    assert board.ticket(tid)["closed_at"] == "2026-01-01 00:00:00"
    assert [e["event_type"] for e in events(board, tid)] == ["ticket.updated"]


def test_put_with_only_an_unchanged_status_is_a_no_op(client, board):
    tid = board.add_ticket("review")
    assert put_status(client, tid, "review").status_code == 200
    assert events(board, tid) == []


def test_rejected_put_changes_no_field(client, board):
    tid = board.add_ticket("done")
    res = client.put(f"/api/v1/tickets/{tid}", json={"status": "todo", "title": "New"})
    assert res.status_code == 422
    assert board.ticket(tid)["title"] == "T"


# --- bulk -------------------------------------------------------------------


def test_bulk_status_is_all_or_nothing(client, board):
    ok, closed = board.add_ticket("in_progress"), board.add_ticket("done")
    res = bulk_status(client, [ok, closed], "review")
    assert res.status_code == 422
    assert f"#{closed}" in res.json()["detail"]
    assert f"#{ok}" not in res.json()["detail"]
    assert board.ticket(ok)["status"] == "in_progress"
    assert events(board, ok) == []


def test_bulk_status_reports_missing_tickets(client, board):
    ok = board.add_ticket("todo")
    res = bulk_status(client, [ok, 9999], "in_progress")
    assert res.status_code == 404
    assert "#9999" in res.json()["detail"]
    assert board.ticket(ok)["status"] == "todo"


def test_bulk_status_counts_only_real_changes(client, board):
    a, b = board.add_ticket("todo"), board.add_ticket("in_progress")
    res = bulk_status(client, [a, a, b], "in_progress")
    assert res.status_code == 200
    assert res.json() == {"updated": 1, "unchanged": 1, "status": "in_progress"}
    assert len(events(board, a)) == 1
    assert events(board, b) == []


# --- closed_at --------------------------------------------------------------


@pytest.mark.parametrize("via", ["done", "put", "bulk"])
def test_closing_records_a_real_timestamp(client, board, via):
    tid = board.add_ticket("in_progress")
    if via == "done":
        client.post(f"/api/v1/tickets/{tid}/done", params={"close_summary": "shipped"})
        assert board.ticket(tid)["close_summary"] == "shipped"
    elif via == "put":
        put_status(client, tid, "done")
    else:
        bulk_status(client, [tid], "done")
    assert TIMESTAMP.fullmatch(board.ticket(tid)["closed_at"] or "")


# --- blockers ---------------------------------------------------------------


def test_failed_block_leaves_the_ticket_untouched(client, board):
    tid = board.add_ticket("in_progress")
    res = client.post(
        f"/api/v1/tickets/{tid}/block", json={"reason": "x", "blocked_by_ticket_id": 9999}
    )
    assert res.status_code >= 400
    assert board.ticket(tid)["status"] == "in_progress"
    assert board.rows("SELECT * FROM blockers") == []


def test_block_then_unblock(client, board):
    tid = board.add_ticket("in_progress")
    client.post(f"/api/v1/tickets/{tid}/block", json={"reason": "waiting"})
    assert [b["status"] for b in board.rows("SELECT status FROM blockers")] == ["active"]
    client.post(f"/api/v1/tickets/{tid}/unblock")
    assert board.ticket(tid)["status"] == "in_progress"
    assert [b["status"] for b in board.rows("SELECT status FROM blockers")] == ["resolved"]


# --- automated closers: agent sessions and merged PRs -------------------------


def end_session(client, board, tid):
    board.conn.execute(
        "INSERT INTO agent_sessions (session_id, agent_id, ticket_id) VALUES ('s1', ?, ?)",
        (board.agent_id, tid),
    )
    return client.post("/api/v1/tracking/sessions/s1/end",
                       json={"status": "completed", "summary": "auto"})


def merge_pr(client, board, tid):
    return client.post(
        "/api/v1/webhooks/github",
        headers={"X-GitHub-Event": "pull_request"},
        json={"action": "closed",
              "pull_request": {"title": f"Fix #{tid}", "number": 7, "merged": True}},
    )


@pytest.mark.parametrize("close", [end_session, merge_pr])
@pytest.mark.parametrize("current", ["todo", "in_progress", "blocked", "review"])
def test_automation_closes_any_open_ticket(client, board, close, current):
    tid = board.add_ticket(current)
    assert close(client, board, tid).status_code == 200
    row = board.ticket(tid)
    assert row["status"] == "done"
    assert TIMESTAMP.fullmatch(row["closed_at"])
    assert {"event_type": "ticket.done", "old_value": current, "new_value": "done"} in events(board, tid)


@pytest.mark.parametrize("close", [end_session, merge_pr])
@pytest.mark.parametrize("current", ["done", "cancelled"])
def test_automation_never_touches_a_closed_ticket(client, board, close, current):
    tid = board.add_ticket(current, close_summary="by hand")
    assert close(client, board, tid).status_code == 200
    row = board.ticket(tid)
    assert (row["status"], row["close_summary"]) == (current, "by hand")
    assert "ticket.done" not in [e["event_type"] for e in events(board, tid)]
    comments = board.rows("SELECT body FROM comments WHERE ticket_id = ?", tid)
    assert not any("automatically moved" in c["body"] for c in comments)


# --- races and legacy data ----------------------------------------------------


def test_stale_writer_gets_409_and_changes_nothing(board):
    """Two agents read 'in_progress'; only the first write may win."""
    tid = board.add_ticket("in_progress")

    async def race():
        async with database.get_db_ctx() as first, database.get_db_ctx() as second:
            select = "SELECT id, status, project_id, title FROM tickets WHERE id = ?"
            seen_by_first = await (await first.execute(select, (tid,))).fetchone()
            seen_by_second = await (await second.execute(select, (tid,))).fetchone()
            await change_status(first, seen_by_first, "done")
            await first.commit()
            with pytest.raises(HTTPException) as exc:
                await change_status(second, seen_by_second, "todo")
            return exc.value.status_code

    assert asyncio.run(race()) == 409
    assert board.ticket(tid)["status"] == "done"
    assert [e["event_type"] for e in events(board, tid)] == ["ticket.done"]


def test_startup_repairs_literal_closed_at(board):
    bad = "datetime('now')"
    logged = board.add_ticket("done", closed_at=bad, updated_at="2026-03-01 00:00:00")
    unlogged = board.add_ticket("done", closed_at=bad, updated_at="2026-03-01 00:00:00")
    good = board.add_ticket("done", closed_at="2026-01-01 00:00:00")
    board.conn.execute(
        "INSERT INTO activity_log (event_type, entity_type, entity_id, created_at) "
        "VALUES ('ticket.done', 'ticket', ?, '2026-02-01 00:00:00')", (logged,)
    )
    asyncio.run(database.init_db())
    assert board.ticket(logged)["closed_at"] == "2026-02-01 00:00:00"
    assert board.ticket(unlogged)["closed_at"] == "2026-03-01 00:00:00"
    assert board.ticket(good)["closed_at"] == "2026-01-01 00:00:00"

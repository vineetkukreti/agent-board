"""The ticket state machine must hold on every path that can change a status."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

import pytest

STATUSES = ("todo", "in_progress", "blocked", "review", "done", "cancelled")

# Written out by hand, not imported, so a change to the service's table has to
# be a deliberate change here too.
LEGAL = {
    ("todo", "in_progress"), ("todo", "cancelled"),
    ("in_progress", "review"), ("in_progress", "done"), ("in_progress", "blocked"),
    ("in_progress", "todo"), ("in_progress", "cancelled"),
    ("blocked", "in_progress"), ("blocked", "cancelled"),
    ("review", "done"), ("review", "in_progress"), ("review", "cancelled"),
}
PAIRS = [(a, b) for a in STATUSES for b in STATUSES if a != b]
ENDPOINTS = {"in_progress": "start", "blocked": "block", "review": "review", "done": "done"}


def assert_timestamp(value):
    datetime.strptime(value, "%Y-%m-%d %H:%M:%S")


def via_put(client, tid, target):
    return client.put(f"/api/v1/tickets/{tid}", json={"status": target})


def via_bulk(client, tid, target):
    return client.post("/api/v1/tickets/bulk/status", json={"ticket_ids": [tid], "status": target})


def via_endpoint(client, tid, target):
    body = {"reason": "waiting"} if target == "blocked" else None
    return client.post(f"/api/v1/tickets/{tid}/{ENDPOINTS[target]}", json=body)


def merge_pr(client, tid):
    return client.post(
        "/api/v1/webhooks/github",
        headers={"X-GitHub-Event": "pull_request"},
        json={
            "action": "closed",
            "pull_request": {"number": 7, "title": f"Fix #{tid}", "merged": True, "html_url": "http://example.test/7"},
            "repository": {"full_name": "org/repo"},
        },
    )


# --- every path x every pair of states --------------------------------------


@pytest.mark.parametrize("change,current,target", [
    (change, current, target)
    for change in (via_put, via_bulk, via_endpoint)
    for current, target in PAIRS
    if change is not via_endpoint or target in ENDPOINTS
])
def test_transition_matrix(client, make_ticket, get_ticket, query, change, current, target):
    tid = make_ticket(current)

    response = change(client, tid, target)

    ticket = get_ticket(tid)
    events = query("SELECT * FROM activity_log WHERE entity_id = ? AND event_type = ?", (tid, f"ticket.{target}"))
    if (current, target) in LEGAL:
        assert response.status_code == 200, response.text
        assert ticket["status"] == target
        assert [(e["old_value"], e["new_value"]) for e in events] == [(current, target)]
        if target in ("done", "cancelled"):
            assert_timestamp(ticket["closed_at"])
        else:
            assert ticket["closed_at"] is None
    else:
        assert response.status_code == 422
        assert isinstance(response.json()["detail"], str)  # the UI toasts this
        assert ticket["status"] == current
        assert events == []


# --- PUT ---------------------------------------------------------------------


def test_put_rejected_status_leaves_other_fields_untouched(client, make_ticket, get_ticket):
    tid = make_ticket("done")
    r = client.put(f"/api/v1/tickets/{tid}", json={"title": "new", "status": "todo"})
    assert r.status_code == 422
    assert get_ticket(tid)["title"] == "T"


def test_put_same_status_still_edits_closed_ticket(client, make_ticket, query):
    """The edit form always resends the current status."""
    tid = make_ticket("done")
    r = client.put(f"/api/v1/tickets/{tid}", json={"title": "new", "status": "done"})
    assert r.status_code == 200
    assert r.json()["title"] == "new"
    assert query("SELECT * FROM activity_log WHERE event_type = 'ticket.done'") == []


def test_put_can_close_with_summary(client, make_ticket):
    tid = make_ticket("review")
    r = client.put(f"/api/v1/tickets/{tid}", json={"status": "done", "close_summary": "shipped"})
    assert r.json()["close_summary"] == "shipped"
    assert_timestamp(r.json()["closed_at"])


# --- bulk --------------------------------------------------------------------


def test_bulk_is_all_or_nothing(client, make_ticket, get_ticket, query):
    ok, bad = make_ticket("in_progress"), make_ticket("todo")
    r = client.post("/api/v1/tickets/bulk/status", json={"ticket_ids": [ok, bad], "status": "done"})
    assert r.status_code == 422
    assert f"#{bad}" in r.json()["detail"]
    assert get_ticket(ok)["status"] == "in_progress"
    assert query("SELECT * FROM activity_log WHERE event_type = 'ticket.done'") == []


def test_bulk_unknown_ticket_is_404(client, make_ticket, get_ticket):
    tid = make_ticket("todo")
    r = client.post("/api/v1/tickets/bulk/status", json={"ticket_ids": [tid, 999999], "status": "cancelled"})
    assert r.status_code == 404
    assert get_ticket(tid)["status"] == "todo"


def test_bulk_counts_only_real_changes(client, make_ticket):
    a, b = make_ticket("todo"), make_ticket("in_progress")
    r = client.post("/api/v1/tickets/bulk/status", json={"ticket_ids": [a, a, b], "status": "in_progress"})
    assert r.status_code == 200
    assert r.json()["updated"] == 1


# --- blockers ----------------------------------------------------------------


@pytest.mark.parametrize("change,target", [(via_endpoint, "in_progress"), (via_put, "cancelled"), (via_bulk, "in_progress")])
def test_leaving_blocked_resolves_blockers(client, make_ticket, query, change, target):
    tid = make_ticket("in_progress")
    assert via_endpoint(client, tid, "blocked").status_code == 200
    assert change(client, tid, target).status_code == 200
    (blocker,) = query("SELECT * FROM blockers WHERE ticket_id = ?", (tid,))
    assert blocker["status"] == "resolved"
    assert_timestamp(blocker["resolved_at"])


def test_block_with_unknown_blocking_ticket_changes_nothing(client, make_ticket, get_ticket):
    tid = make_ticket("in_progress")
    r = client.post(f"/api/v1/tickets/{tid}/block", json={"reason": "x", "blocked_by_ticket_id": 999999})
    assert r.status_code == 422
    assert get_ticket(tid)["status"] == "in_progress"


# --- automated closers -------------------------------------------------------


def start_session(query, ticket_id):
    query("INSERT INTO agent_sessions (session_id, agent_id, ticket_id) VALUES ('s1', 9001, ?)", (ticket_id,))


@pytest.mark.parametrize("current,expected", [
    ("in_progress", "done"), ("review", "done"),
    # An agent process exiting is not evidence that this work was finished.
    ("todo", "todo"), ("blocked", "blocked"), ("cancelled", "cancelled"),
])
def test_completed_session_closes_only_active_work(client, make_ticket, get_ticket, query, current, expected):
    tid = make_ticket(current)
    start_session(query, tid)
    r = client.post("/api/v1/tracking/sessions/s1/end", json={"status": "completed", "summary": "all good"})
    assert r.status_code == 200
    ticket = get_ticket(tid)
    assert ticket["status"] == expected
    events = query("SELECT * FROM activity_log WHERE event_type = 'ticket.done'")
    if expected == "done":
        assert ticket["close_summary"] == "all good"
        assert_timestamp(ticket["closed_at"])
        assert len(events) == 1
    else:
        assert ticket["close_summary"] is None
        assert events == []


def test_errored_session_does_not_close_ticket(client, make_ticket, get_ticket, query):
    tid = make_ticket("in_progress")
    start_session(query, tid)
    client.post("/api/v1/tracking/sessions/s1/end", json={"status": "error"})
    assert get_ticket(tid)["status"] == "in_progress"


@pytest.mark.parametrize("last_status,expected", [("in_progress", "completed"), ("blocked", "active")])
def test_sprint_completes_only_when_last_ticket_closes(client, make_ticket, query, last_status, expected):
    query("INSERT INTO sprints (id, name, project_id, status) VALUES (9001, 'S', 9001, 'active')")
    make_ticket("done", sprint_id=9001)
    start_session(query, make_ticket(last_status, sprint_id=9001))
    client.post("/api/v1/tracking/sessions/s1/end", json={"status": "completed"})
    assert query("SELECT status FROM sprints WHERE id = 9001")[0]["status"] == expected


@pytest.mark.parametrize("current", ["todo", "in_progress", "blocked", "review"])
def test_merged_pr_closes_any_open_ticket(client, make_ticket, get_ticket, query, current):
    tid = make_ticket(current)
    query("INSERT INTO blockers (ticket_id, reason) VALUES (?, 'x')", (tid,))
    assert merge_pr(client, tid).status_code == 200
    assert get_ticket(tid)["status"] == "done"
    assert_timestamp(get_ticket(tid)["closed_at"])
    if current == "blocked":
        assert query("SELECT status FROM blockers WHERE ticket_id = ?", (tid,)) == [{"status": "resolved"}]


def test_merged_pr_does_not_revive_or_misreport_cancelled_ticket(client, make_ticket, get_ticket, query):
    tid = make_ticket("cancelled")
    merge_pr(client, tid)
    assert get_ticket(tid)["status"] == "cancelled"
    (comment,) = query("SELECT body FROM comments WHERE ticket_id = ?", (tid,))
    assert "moved to **done**" not in comment["body"]


# --- creation, concurrency, repair, docs --------------------------------------


@pytest.mark.parametrize("status,closed", [("todo", False), ("in_progress", False), ("done", True), ("cancelled", True)])
def test_created_ticket_closed_at_matches_status(client, status, closed):
    r = client.post("/api/v1/tickets/", json={"title": "x", "project_id": 9001, "status": status})
    assert r.status_code == 201
    if closed:
        assert_timestamp(r.json()["closed_at"])
    else:
        assert r.json()["closed_at"] is None


def test_stale_read_cannot_overwrite_a_concurrent_transition(client, make_ticket, get_ticket, db_path):
    """Two agents read 'todo'; only the first claim may win."""
    import asyncio

    import aiosqlite
    from fastapi import HTTPException

    from app.services.ticket_lifecycle import apply_transition

    tid = make_ticket("todo")
    stale = get_ticket(tid)
    assert via_endpoint(client, tid, "in_progress").status_code == 200

    async def second_claim():
        async with aiosqlite.connect(db_path) as db:
            db.row_factory = aiosqlite.Row
            await apply_transition(db, stale, "cancelled")
            await db.commit()

    with pytest.raises(HTTPException) as exc:
        asyncio.run(second_claim())
    assert exc.value.status_code == 409
    assert get_ticket(tid)["status"] == "in_progress"


def test_startup_repairs_literal_closed_at(client, make_ticket, get_ticket, query):
    """Older versions of /done stored the text "datetime('now')"."""
    import asyncio

    from app.database import init_db

    logged, unlogged, healthy = make_ticket("done"), make_ticket("done"), make_ticket("done")
    query("UPDATE tickets SET closed_at = 'datetime(''now'')', updated_at = '2026-02-02 00:00:00'")
    query("UPDATE tickets SET closed_at = '2026-03-03 00:00:00' WHERE id = ?", (healthy,))
    query(
        "INSERT INTO activity_log (event_type, entity_type, entity_id, created_at) "
        "VALUES ('ticket.done', 'ticket', ?, '2026-01-01 00:00:00')",
        (logged,),
    )
    asyncio.run(init_db())
    assert get_ticket(logged)["closed_at"] == "2026-01-01 00:00:00"
    assert get_ticket(unlogged)["closed_at"] == "2026-02-02 00:00:00"
    assert get_ticket(healthy)["closed_at"] == "2026-03-03 00:00:00"


def test_docs_table_matches_state_machine():
    doc = (Path(__file__).parents[2] / "docs" / "ticket-lifecycle.md").read_text()
    documented = {
        (m.group(1), target)
        for m in re.finditer(r"^\| `(\w+)` \| (.+?) \|", doc, re.M)
        for target in re.findall(r"`(\w+)`", m.group(2))
    }
    assert documented == LEGAL
    diagram = set(re.findall(r"^\s+(\w+) --> (\w+)", doc, re.M))
    assert diagram == LEGAL

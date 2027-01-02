"""Tests for ticket withdrawal scope lists and cleanup verification checks."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.agent_sdk import AgentBoard  # noqa: E402


def _create_ticket(
    client: TestClient,
    headers: dict[str, str],
    project_id: int,
    *,
    title: str = "Add dark mode toggle",
    priority: str = "p1",
    assignee_id: int | None = None,
    sprint_id: int | None = None,
) -> dict:
    payload: dict = {
        "title": title,
        "project_id": project_id,
        "priority": priority,
    }
    if assignee_id is not None:
        payload["assignee_id"] = assignee_id
    if sprint_id is not None:
        payload["sprint_id"] = sprint_id

    resp = client.post("/api/v1/tickets/", json=payload, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


def _finish_ticket(client: TestClient, headers: dict[str, str], ticket_id: int) -> dict:
    start = client.post(f"/api/v1/tickets/{ticket_id}/start", headers=headers)
    assert start.status_code == 200, start.text
    done = client.post(
        f"/api/v1/tickets/{ticket_id}/done",
        params={"close_summary": "Implemented and tested"},
        headers=headers,
    )
    assert done.status_code == 200, done.text
    return done.json()


# ---------------------------------------------------------------------------
# Core withdrawal behavior
# ---------------------------------------------------------------------------


def test_withdraw_before_any_work_needs_no_followup(
    client: TestClient,
    admin_headers: dict[str, str],
    seed_project_and_agent: dict,
):
    project_id = seed_project_and_agent["project"]["id"]
    ticket = _create_ticket(client, admin_headers, project_id, title="Unused spike")

    resp = client.post(
        f"/api/v1/tickets/{ticket['id']}/withdraw",
        json={"reason": "Stakeholder deprioritized before kickoff"},
        headers=admin_headers,
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()

    assert data["followup_created"] is False
    assert data["followup_ticket"] is None
    assert data["ticket"]["status"] == "cancelled"
    assert data["ticket"]["closed_at"] is not None
    assert data["withdrawal"]["had_work"] is False
    assert data["withdrawal"]["followup_ticket_id"] is None

    # Confirm no extra ticket was created
    all_tickets = client.get("/api/v1/tickets/", params={"project_id": project_id}).json()
    assert all_tickets["pagination"]["total"] == 1

    # Confirm GET /withdrawal reflects withdrawn without follow-up
    info = client.get(f"/api/v1/tickets/{ticket['id']}/withdrawal").json()
    assert info["is_withdrawn"] is True
    assert info["is_cleanup_followup"] is False
    assert info["followup_ticket"] is None


def test_withdraw_finished_ticket_requires_must_remove_list(
    client: TestClient,
    admin_headers: dict[str, str],
    seed_project_and_agent: dict,
):
    project_id = seed_project_and_agent["project"]["id"]
    ticket = _create_ticket(client, admin_headers, project_id, title="Ship CSV export")
    _finish_ticket(client, admin_headers, ticket["id"])

    # Missing must_remove -> 422
    resp = client.post(
        f"/api/v1/tickets/{ticket['id']}/withdraw",
        json={"reason": "Feature cancelled", "must_remove": ["   "], "must_keep": ["Keep audit log"]},
        headers=admin_headers,
    )
    assert resp.status_code == 422
    assert "must_remove" in resp.json()["detail"]

    # Ticket remains done and untouched
    fetched = client.get(f"/api/v1/tickets/{ticket['id']}").json()
    assert fetched["status"] == "done"


def test_withdraw_finished_ticket_opens_followup_with_both_lists(
    client: TestClient,
    admin_headers: dict[str, str],
    seed_project_and_agent: dict,
):
    project_id = seed_project_and_agent["project"]["id"]
    agent_id = seed_project_and_agent["agent"]["id"]
    ticket = _create_ticket(
        client,
        admin_headers,
        project_id,
        title="Add billing banner",
        priority="p0",
        assignee_id=agent_id,
    )
    _finish_ticket(client, admin_headers, ticket["id"])

    resp = client.post(
        f"/api/v1/tickets/{ticket['id']}/withdraw",
        json={
            "reason": "Legal asked to roll back banner",
            "must_remove": ["Remove BillingBanner component", "Remove /api/v1/banner route"],
            "must_keep": ["Keep invoice table migration", "Keep pricing constants"],
        },
        headers=admin_headers,
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()

    assert data["ticket"]["status"] == "cancelled"
    assert data["followup_created"] is True
    followup = data["followup_ticket"]
    assert followup is not None
    assert followup["status"] == "todo"
    assert followup["parent_id"] == ticket["id"]
    assert followup["priority"] == "p0"
    assert followup["assignee_id"] == agent_id
    assert "withdrawal-cleanup" in json.loads(followup["tags"])

    # Description shows both lists clearly
    desc = followup["description"]
    assert "### What must go" in desc
    assert "- Remove BillingBanner component" in desc
    assert "- Remove /api/v1/banner route" in desc
    assert "### What must stay" in desc
    assert "- Keep invoice table migration" in desc
    assert "- Keep pricing constants" in desc

    cleanup = followup["withdrawal_cleanup"]
    assert cleanup["must_keep_answered"] is True
    assert cleanup["must_keep_display"] == ["Keep invoice table migration", "Keep pricing constants"]
    assert cleanup["checks"]["must_remove"]["verified"] is False
    assert cleanup["checks"]["must_keep"]["verified"] is False

    # GET /tickets/{id}/withdrawal links both sides
    src_info = client.get(f"/api/v1/tickets/{ticket['id']}/withdrawal").json()
    assert src_info["is_withdrawn"] is True
    assert src_info["followup_ticket"]["id"] == followup["id"]
    assert src_info["followup_ticket"]["ready_to_close"] is False

    f_info = client.get(f"/api/v1/tickets/{followup['id']}/withdrawal").json()
    assert f_info["is_cleanup_followup"] is True
    assert f_info["source_ticket"]["id"] == ticket["id"]
    assert f_info["missing_checks"] == ["must_remove", "must_keep"]
    assert f_info["ready_to_close"] is False


def test_withdraw_with_empty_must_keep_shows_not_answered(
    client: TestClient,
    admin_headers: dict[str, str],
    seed_project_and_agent: dict,
):
    project_id = seed_project_and_agent["project"]["id"]
    ticket = _create_ticket(client, admin_headers, project_id, title="Add beta search bar")
    _finish_ticket(client, admin_headers, ticket["id"])

    resp = client.post(
        f"/api/v1/tickets/{ticket['id']}/withdraw",
        json={
            "reason": "Reverting beta search",
            "must_remove": ["Remove BetaSearchBar component", "Remove /search/beta endpoint"],
            "must_keep": [],
        },
        headers=admin_headers,
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    followup = data["followup_ticket"]

    assert data["withdrawal"]["must_keep"] == []
    assert data["withdrawal"]["must_keep_answered"] is False
    assert data["withdrawal"]["must_keep_display"] == "not answered"

    cleanup = followup["withdrawal_cleanup"]
    assert cleanup["must_keep"] == []
    assert cleanup["must_keep_answered"] is False
    assert cleanup["must_keep_display"] == "not answered"

    # Follow-up description explicitly displays "not answered" under "What must stay"
    assert "### What must stay\nnot answered" in followup["description"]

    # Closing still requires checking both lists (even when must_keep was not answered)
    client.post(f"/api/v1/tickets/{followup['id']}/start", headers=admin_headers)
    only_remove = client.post(
        f"/api/v1/tickets/{followup['id']}/withdrawal-checks",
        json={"must_remove_verified": True, "must_remove_note": "Deleted component and route"},
        headers=admin_headers,
    )
    assert only_remove.status_code == 200
    assert only_remove.json()["missing_checks"] == ["must_keep"]

    blocked_close = client.post(f"/api/v1/tickets/{followup['id']}/done", headers=admin_headers)
    assert blocked_close.status_code == 422
    assert "must_keep" in blocked_close.json()["detail"]


def test_withdraw_already_cancelled_ticket_fails(
    client: TestClient,
    admin_headers: dict[str, str],
    seed_project_and_agent: dict,
):
    project_id = seed_project_and_agent["project"]["id"]
    ticket = _create_ticket(client, admin_headers, project_id, title="Cancel once")

    first = client.post(f"/api/v1/tickets/{ticket['id']}/withdraw", json={}, headers=admin_headers)
    assert first.status_code == 200

    second = client.post(f"/api/v1/tickets/{ticket['id']}/withdraw", json={}, headers=admin_headers)
    assert second.status_code == 422
    assert "already cancelled" in second.json()["detail"].lower()


def test_withdraw_in_progress_ticket_with_session_and_touched_files_requires_followup(
    client: TestClient,
    admin_headers: dict[str, str],
    seed_project_and_agent: dict,
):
    agent_headers = seed_project_and_agent["agent_headers"]
    reg = client.post(
        "/api/v1/tracking/auto-register",
        json={
            "agent_name": seed_project_and_agent["agent"]["name"],
            "task_title": "Build experimental cache",
            "task_description": "Add redis cache wrapper",
            "cwd": "/tmp/withdrawal-demo",
            "session_id": "sess-withdraw-files-1",
        },
        headers=agent_headers,
    )
    assert reg.status_code == 201, reg.text
    ticket_id = reg.json()["ticket_id"]

    # Log a tool call editing a file
    log_resp = client.post(
        "/api/v1/tracking/tool-usage",
        json={
            "events": [
                {
                    "session_id": "sess-withdraw-files-1",
                    "tool_name": "Edit",
                    "file_path": "backend/app/cache.py",
                    "lines_added": 45,
                    "lines_removed": 0,
                }
            ]
        },
        headers=agent_headers,
    )
    assert log_resp.status_code == 201

    # Trying to withdraw without must_remove fails because session + tool usage exist
    no_list = client.post(
        f"/api/v1/tickets/{ticket_id}/withdraw",
        json={"reason": "No longer needed"},
        headers=admin_headers,
    )
    assert no_list.status_code == 422

    # With must_remove, follow-up ticket is created and lists touched files
    ok = client.post(
        f"/api/v1/tickets/{ticket_id}/withdraw",
        json={"reason": "Drop cache experiment", "must_remove": ["Delete cache.py"]},
        headers=admin_headers,
    )
    assert ok.status_code == 200, ok.text
    followup = ok.json()["followup_ticket"]
    assert followup["withdrawal_cleanup"]["touched_files"] == ["backend/app/cache.py"]
    assert "`backend/app/cache.py`" in followup["description"]


def test_withdraw_from_completed_sprint_does_not_reopen_completed_sprint(
    client: TestClient,
    admin_headers: dict[str, str],
    seed_project_and_agent: dict,
):
    project_id = seed_project_and_agent["project"]["id"]

    s1 = client.post(
        "/api/v1/sprints/",
        json={"name": "Sprint 1", "project_id": project_id},
        headers=admin_headers,
    ).json()
    client.post(f"/api/v1/sprints/{s1['id']}/activate", headers=admin_headers)
    ticket = _create_ticket(client, admin_headers, project_id, title="Ship v1 widget", sprint_id=s1["id"])
    _finish_ticket(client, admin_headers, ticket["id"])
    client.post(f"/api/v1/sprints/{s1['id']}/complete", headers=admin_headers)

    # Create and activate Sprint 2
    s2 = client.post(
        "/api/v1/sprints/",
        json={"name": "Sprint 2", "project_id": project_id},
        headers=admin_headers,
    ).json()
    client.post(f"/api/v1/sprints/{s2['id']}/activate", headers=admin_headers)

    resp = client.post(
        f"/api/v1/tickets/{ticket['id']}/withdraw",
        json={"must_remove": ["Remove v1 widget"], "must_keep": ["Keep v1 analytics events"]},
        headers=admin_headers,
    )
    assert resp.status_code == 200, resp.text
    followup = resp.json()["followup_ticket"]
    assert followup["sprint_id"] == s2["id"]


# ---------------------------------------------------------------------------
# Close-gate enforcement across all close paths
# ---------------------------------------------------------------------------


def test_cleanup_ticket_close_enforced_across_done_put_and_bulk(
    client: TestClient,
    admin_headers: dict[str, str],
    seed_project_and_agent: dict,
):
    project_id = seed_project_and_agent["project"]["id"]
    ticket = _create_ticket(client, admin_headers, project_id, title="Add export modal")
    _finish_ticket(client, admin_headers, ticket["id"])

    withdraw = client.post(
        f"/api/v1/tickets/{ticket['id']}/withdraw",
        json={
            "must_remove": ["Remove ExportModal.jsx"],
            "must_keep": ["Keep CSV helper"],
        },
        headers=admin_headers,
    ).json()
    followup_id = withdraw["followup_ticket"]["id"]

    # Also create a normal ticket for bulk-status atomicity check
    normal = _create_ticket(client, admin_headers, project_id, title="Normal ticket")
    client.post(f"/api/v1/tickets/{followup_id}/start", headers=admin_headers)

    # 1. POST /done blocked with neither check
    r_done = client.post(f"/api/v1/tickets/{followup_id}/done", headers=admin_headers)
    assert r_done.status_code == 422
    assert "must_remove" in r_done.json()["detail"]
    assert "must_keep" in r_done.json()["detail"]

    # 2. PUT status='done' blocked
    r_put = client.put(
        f"/api/v1/tickets/{followup_id}",
        json={"status": "done"},
        headers=admin_headers,
    )
    assert r_put.status_code == 422

    # 3. Attempting to wipe metadata via PUT cannot erase withdrawal_cleanup gate
    r_meta = client.put(
        f"/api/v1/tickets/{followup_id}",
        json={"metadata": json.dumps({"note": "attempting reset"})},
        headers=admin_headers,
    )
    assert r_meta.status_code == 200
    r_put_after = client.put(
        f"/api/v1/tickets/{followup_id}",
        json={"status": "done"},
        headers=admin_headers,
    )
    assert r_put_after.status_code == 422

    # 4. POST /bulk/status blocked atomically (neither ticket updated)
    r_bulk = client.post(
        "/api/v1/tickets/bulk/status",
        json={"ticket_ids": [followup_id, normal["id"]], "status": "done"},
        headers=admin_headers,
    )
    assert r_bulk.status_code == 422
    assert client.get(f"/api/v1/tickets/{normal['id']}").json()["status"] == "todo"

    # 5. Checking only must_keep still blocks
    c1 = client.post(
        f"/api/v1/tickets/{followup_id}/withdrawal-checks",
        json={"must_keep_verified": True, "must_keep_note": "CSV helper tests still pass"},
        headers=admin_headers,
    )
    assert c1.status_code == 200
    assert c1.json()["missing_checks"] == ["must_remove"]
    assert client.post(f"/api/v1/tickets/{followup_id}/done", headers=admin_headers).status_code == 422

    # 6. Checking must_remove too -> ready_to_close=True
    c2 = client.post(
        f"/api/v1/tickets/{followup_id}/withdrawal-checks",
        json={"must_remove_verified": True, "must_remove_note": "ExportModal.jsx removed"},
        headers=admin_headers,
    )
    assert c2.status_code == 200
    assert c2.json()["ready_to_close"] is True

    # 7. Unchecking must_keep blocks again
    c3 = client.post(
        f"/api/v1/tickets/{followup_id}/withdrawal-checks",
        json={"must_keep_verified": False},
        headers=admin_headers,
    )
    assert c3.json()["ready_to_close"] is False
    assert client.post(f"/api/v1/tickets/{followup_id}/done", headers=admin_headers).status_code == 422

    # 8. Re-verifying allows closing via POST /done
    client.post(
        f"/api/v1/tickets/{followup_id}/withdrawal-checks",
        json={"must_keep_verified": True, "must_keep_note": "Re-verified"},
        headers=admin_headers,
    )
    ok_done = client.post(
        f"/api/v1/tickets/{followup_id}/done",
        json={"close_summary": "Cleanup verified"},
        headers=admin_headers,
    )
    assert ok_done.status_code == 200, ok_done.text
    assert ok_done.json()["status"] == "done"
    assert ok_done.json()["close_summary"] == "Cleanup verified"


def test_cleanup_ticket_inline_checks_on_done_endpoint(
    client: TestClient,
    admin_headers: dict[str, str],
    seed_project_and_agent: dict,
):
    project_id = seed_project_and_agent["project"]["id"]
    ticket = _create_ticket(client, admin_headers, project_id, title="Add onboarding tour")
    _finish_ticket(client, admin_headers, ticket["id"])

    followup_id = client.post(
        f"/api/v1/tickets/{ticket['id']}/withdraw",
        json={"must_remove": ["Remove tour overlay"], "must_keep": ["Keep welcome toast"]},
        headers=admin_headers,
    ).json()["followup_ticket"]["id"]
    client.post(f"/api/v1/tickets/{followup_id}/start", headers=admin_headers)

    # Partial inline check fails without mutating DB
    partial = client.post(
        f"/api/v1/tickets/{followup_id}/done",
        json={"must_remove_checked": True, "must_remove_note": "Removed overlay"},
        headers=admin_headers,
    )
    assert partial.status_code == 422
    info_after_partial = client.get(f"/api/v1/tickets/{followup_id}/withdrawal").json()
    assert info_after_partial["missing_checks"] == ["must_remove", "must_keep"]

    # Both inline checks pass and close cleanly
    full = client.post(
        f"/api/v1/tickets/{followup_id}/done",
        json={
            "close_summary": "Tour removed and toast intact",
            "must_remove_checked": True,
            "must_remove_note": "Overlay deleted",
            "must_keep_checked": True,
            "must_keep_note": "Welcome toast verified",
        },
        headers=admin_headers,
    )
    assert full.status_code == 200, full.text
    assert full.json()["status"] == "done"


def test_session_end_holds_cleanup_ticket_in_review_until_checks_verified(
    client: TestClient,
    admin_headers: dict[str, str],
    seed_project_and_agent: dict,
):
    project_id = seed_project_and_agent["project"]["id"]
    agent_id = seed_project_and_agent["agent"]["id"]
    agent_headers = seed_project_and_agent["agent_headers"]

    ticket = _create_ticket(client, admin_headers, project_id, title="Add shortcut bar")
    _finish_ticket(client, admin_headers, ticket["id"])
    followup_id = client.post(
        f"/api/v1/tickets/{ticket['id']}/withdraw",
        json={"must_remove": ["Remove shortcut bar"], "must_keep": []},
        headers=admin_headers,
    ).json()["followup_ticket"]["id"]
    client.post(f"/api/v1/tickets/{followup_id}/start", headers=admin_headers)

    # Link an active tracking session directly to the cleanup ticket
    import sqlite3
    from app import database

    conn = sqlite3.connect(str(database._resolved_db_path()))
    conn.execute(
        "INSERT INTO agent_sessions (session_id, agent_id, ticket_id, project_id, status) "
        "VALUES (?, ?, ?, ?, 'active')",
        ("sess-cleanup-hold", agent_id, followup_id, project_id),
    )
    conn.commit()
    conn.close()

    # Completing the session must NOT auto-close the cleanup ticket
    end_resp = client.post(
        "/api/v1/tracking/sessions/sess-cleanup-hold/end",
        json={"status": "completed", "summary": "Ran cleanup script"},
        headers=agent_headers,
    )
    assert end_resp.status_code == 200, end_resp.text
    end_data = end_resp.json()
    assert end_data["ticket_auto_closed"] is False
    assert end_data["pending_withdrawal_checks"] == ["must_remove", "must_keep"]

    fetched = client.get(f"/api/v1/tickets/{followup_id}").json()
    assert fetched["status"] == "review"


def test_github_pr_merge_does_not_autoclose_unchecked_cleanup_ticket(
    client: TestClient,
    admin_headers: dict[str, str],
    seed_project_and_agent: dict,
):
    project_id = seed_project_and_agent["project"]["id"]
    ticket = _create_ticket(client, admin_headers, project_id, title="Add promo popup")
    _finish_ticket(client, admin_headers, ticket["id"])
    followup_id = client.post(
        f"/api/v1/tickets/{ticket['id']}/withdraw",
        json={"must_remove": ["Remove promo popup"], "must_keep": ["Keep modal base"]},
        headers=admin_headers,
    ).json()["followup_ticket"]["id"]
    client.post(f"/api/v1/tickets/{followup_id}/start", headers=admin_headers)

    pr_payload = {
        "action": "closed",
        "repository": {"full_name": "acme/agent-board"},
        "pull_request": {
            "number": 99,
            "title": f"Revert promo popup (#{followup_id})",
            "body": "",
            "html_url": "https://github.com/acme/agent-board/pull/99",
            "merged": True,
            "head": {"ref": f"cleanup-{followup_id}"},
        },
    }
    wh_resp = client.post(
        "/api/v1/webhooks/github",
        json=pr_payload,
        headers={"X-GitHub-Event": "pull_request"},
    )
    assert wh_resp.status_code == 200, wh_resp.text

    fetched = client.get(f"/api/v1/tickets/{followup_id}").json()
    assert fetched["status"] == "review"
    assert any("withdrawal cleanup checks" in c["body"].lower() for c in fetched["comments"])


def test_withdrawal_auth_and_validation_errors(
    client: TestClient,
    admin_headers: dict[str, str],
    seed_project_and_agent: dict,
):
    project_id = seed_project_and_agent["project"]["id"]
    normal = _create_ticket(client, admin_headers, project_id, title="Regular task")

    # Unauthenticated calls -> 401
    assert client.post(f"/api/v1/tickets/{normal['id']}/withdraw", json={}).status_code == 401
    assert (
        client.post(
            f"/api/v1/tickets/{normal['id']}/withdrawal-checks",
            json={"must_remove_verified": True},
        ).status_code
        == 401
    )

    # Recording checks on a non-cleanup ticket -> 422
    non_cleanup = client.post(
        f"/api/v1/tickets/{normal['id']}/withdrawal-checks",
        json={"must_remove_verified": True},
        headers=admin_headers,
    )
    assert non_cleanup.status_code == 422

    # Invalid priority -> 422
    bad_prio = client.post(
        f"/api/v1/tickets/{normal['id']}/withdraw",
        json={"priority": "p9"},
        headers=admin_headers,
    )
    assert bad_prio.status_code == 422

    # Missing assignee -> 404
    bad_assignee = client.post(
        f"/api/v1/tickets/{normal['id']}/withdraw",
        json={"assignee_id": 99999},
        headers=admin_headers,
    )
    assert bad_assignee.status_code == 404

    # Missing ticket -> 404
    assert client.post("/api/v1/tickets/99999/withdraw", json={}, headers=admin_headers).status_code == 404
    assert client.get("/api/v1/tickets/99999/withdrawal").status_code == 404


# ---------------------------------------------------------------------------
# Agent SDK helper tests
# ---------------------------------------------------------------------------


def test_agent_sdk_withdrawal_methods():
    board = AgentBoard(url="http://localhost:8001", api_key="test-key", agent_name="sdk-bot")
    calls: list[tuple] = []

    def fake_http(method, url, payload=None, api_key=None, params=None):
        calls.append((method, url, payload, api_key, params))
        return 200, {"ok": True}

    with patch("tools.agent_sdk._http", side_effect=fake_http):
        board.withdraw_ticket(
            42,
            reason="Rolled back",
            must_remove=["Remove X"],
            must_keep=[],
        )
        board.record_withdrawal_checks(
            43,
            must_remove_verified=True,
            must_remove_note="Deleted X",
            must_keep_verified=True,
            must_keep_note="Regression suite passed",
        )
        board.get_withdrawal(43)
        board.done_ticket(
            43,
            summary="Verified",
            must_remove_checked=True,
            must_keep_checked=True,
        )

    assert calls[0][0] == "POST"
    assert calls[0][1] == "http://localhost:8001/api/v1/tickets/42/withdraw"
    assert calls[0][2] == {
        "reason": "Rolled back",
        "must_remove": ["Remove X"],
        "must_keep": [],
    }

    assert calls[1][0] == "POST"
    assert calls[1][1] == "http://localhost:8001/api/v1/tickets/43/withdrawal-checks"
    assert calls[1][2] == {
        "must_remove_verified": True,
        "must_remove_note": "Deleted X",
        "must_keep_verified": True,
        "must_keep_note": "Regression suite passed",
    }

    assert calls[2][0] == "GET"
    assert calls[2][1] == "http://localhost:8001/api/v1/tickets/43/withdrawal"

    assert calls[3][0] == "POST"
    assert "http://localhost:8001/api/v1/tickets/43/done?close_summary=Verified" == calls[3][1]
    assert calls[3][2] == {"must_remove_checked": True, "must_keep_checked": True}


def test_withdraw_resolves_active_blockers_and_handles_omitted_must_keep(
    client: TestClient,
    admin_headers: dict[str, str],
    seed_project_and_agent: dict,
):
    project_id = seed_project_and_agent["project"]["id"]
    ticket = _create_ticket(client, admin_headers, project_id, title="Add webhook retry UI")
    client.post(f"/api/v1/tickets/{ticket['id']}/start", headers=admin_headers)
    client.post(
        f"/api/v1/tickets/{ticket['id']}/block",
        json={"reason": "Waiting on design review"},
        headers=admin_headers,
    )

    # Explicitly provide must_remove while omitting must_keep completely (None)
    resp = client.post(
        f"/api/v1/tickets/{ticket['id']}/withdraw",
        json={"reason": "Cancelled during block", "must_remove": ["Remove draft retry toggle"]},
        headers=admin_headers,
    )
    assert resp.status_code == 200, resp.text
    followup = resp.json()["followup_ticket"]
    assert followup["withdrawal_cleanup"]["must_keep_answered"] is False
    assert followup["withdrawal_cleanup"]["must_keep_display"] == "not answered"
    assert "### What must stay\nnot answered" in followup["description"]

    # Active blocker on the withdrawn ticket must be resolved
    blockers = client.get(f"/api/v1/tickets/{ticket['id']}/blockers").json()["data"]
    assert len(blockers) == 1
    assert blockers[0]["status"] == "resolved"


def test_withdraw_review_ticket_requires_must_remove_while_unused_in_progress_needs_no_followup(
    client: TestClient,
    admin_headers: dict[str, str],
    seed_project_and_agent: dict,
):
    project_id = seed_project_and_agent["project"]["id"]

    # Ticket in review -> work exists -> requires must_remove
    in_review = _create_ticket(client, admin_headers, project_id, title="Review-stage feature")
    client.post(f"/api/v1/tickets/{in_review['id']}/start", headers=admin_headers)
    client.post(f"/api/v1/tickets/{in_review['id']}/review", headers=admin_headers)
    r_review = client.post(
        f"/api/v1/tickets/{in_review['id']}/withdraw",
        json={"reason": "Cancelled in review"},
        headers=admin_headers,
    )
    assert r_review.status_code == 422

    # Ticket moved to in_progress with zero sessions/tool calls/PRs -> no work recorded -> no follow-up
    empty_ip = _create_ticket(client, admin_headers, project_id, title="Accidental start")
    client.post(f"/api/v1/tickets/{empty_ip['id']}/start", headers=admin_headers)
    r_ip = client.post(
        f"/api/v1/tickets/{empty_ip['id']}/withdraw",
        json={"reason": "Started by mistake"},
        headers=admin_headers,
    )
    assert r_ip.status_code == 200, r_ip.text
    assert r_ip.json()["followup_created"] is False


def test_session_end_and_github_merge_autoclose_once_both_checks_are_verified(
    client: TestClient,
    admin_headers: dict[str, str],
    seed_project_and_agent: dict,
):
    import sqlite3
    from app import database

    project_id = seed_project_and_agent["project"]["id"]
    agent_id = seed_project_and_agent["agent"]["id"]
    agent_headers = seed_project_and_agent["agent_headers"]

    # Case 1: session end auto-closes after both checks verified
    t1 = _create_ticket(client, admin_headers, project_id, title="Feature A")
    _finish_ticket(client, admin_headers, t1["id"])
    f1_id = client.post(
        f"/api/v1/tickets/{t1['id']}/withdraw",
        json={"must_remove": ["Remove A"], "must_keep": ["Keep B"]},
        headers=admin_headers,
    ).json()["followup_ticket"]["id"]
    client.post(f"/api/v1/tickets/{f1_id}/start", headers=admin_headers)
    client.post(
        f"/api/v1/tickets/{f1_id}/withdrawal-checks",
        json={"must_remove_verified": True, "must_keep_verified": True},
        headers=admin_headers,
    )

    conn = sqlite3.connect(str(database._resolved_db_path()))
    conn.execute(
        "INSERT INTO agent_sessions (session_id, agent_id, ticket_id, project_id, status) "
        "VALUES (?, ?, ?, ?, 'active')",
        ("sess-cleanup-ready", agent_id, f1_id, project_id),
    )
    conn.commit()
    conn.close()

    end_resp = client.post(
        "/api/v1/tracking/sessions/sess-cleanup-ready/end",
        json={"status": "completed", "summary": "Cleanup complete"},
        headers=agent_headers,
    )
    assert end_resp.status_code == 200, end_resp.text
    assert end_resp.json()["ticket_auto_closed"] is True
    assert client.get(f"/api/v1/tickets/{f1_id}").json()["status"] == "done"

    # Case 2: GitHub PR merge auto-closes after both checks verified
    t2 = _create_ticket(client, admin_headers, project_id, title="Feature C")
    _finish_ticket(client, admin_headers, t2["id"])
    f2_id = client.post(
        f"/api/v1/tickets/{t2['id']}/withdraw",
        json={"must_remove": ["Remove C"], "must_keep": ["Keep D"]},
        headers=admin_headers,
    ).json()["followup_ticket"]["id"]
    client.post(f"/api/v1/tickets/{f2_id}/start", headers=admin_headers)
    client.post(
        f"/api/v1/tickets/{f2_id}/withdrawal-checks",
        json={"must_remove_verified": True, "must_keep_verified": True},
        headers=admin_headers,
    )

    wh_resp = client.post(
        "/api/v1/webhooks/github",
        json={
            "action": "closed",
            "repository": {"full_name": "acme/agent-board"},
            "pull_request": {
                "number": 100,
                "title": f"Revert Feature C (#{f2_id})",
                "body": "",
                "html_url": "https://github.com/acme/agent-board/pull/100",
                "merged": True,
                "head": {"ref": f"cleanup-{f2_id}"},
            },
        },
        headers={"X-GitHub-Event": "pull_request"},
    )
    assert wh_resp.status_code == 200, wh_resp.text
    assert client.get(f"/api/v1/tickets/{f2_id}").json()["status"] == "done"

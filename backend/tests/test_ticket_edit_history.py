"""Tests for ticket edit audit history, field diffs, actor attribution, and unassigning."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import database
from app.services.ticket_audit import compute_field_changes, compute_text_diff


# ---------------------------------------------------------------------------
# Unit tests — diff & field-change helpers
# ---------------------------------------------------------------------------


def test_compute_text_diff_highlights_requirement_weakening():
    old_text = "Must keep the audit log. Not tested yet."
    new_text = "Could keep the audit log. Tested."

    segments = compute_text_diff(old_text, new_text)

    reconstructed_old = "".join(s["text"] for s in segments if s["op"] in ("equal", "delete"))
    reconstructed_new = "".join(s["text"] for s in segments if s["op"] in ("equal", "insert"))
    assert reconstructed_old == old_text
    assert reconstructed_new == new_text

    deleted = [s["text"] for s in segments if s["op"] == "delete"]
    inserted = [s["text"] for s in segments if s["op"] == "insert"]
    assert "Must" in deleted
    assert "Could" in inserted


def test_compute_text_diff_edge_cases():
    assert compute_text_diff(None, None) == []
    assert compute_text_diff("", "") == []
    assert compute_text_diff(None, "Added text") == [{"op": "insert", "text": "Added text"}]
    assert compute_text_diff("Removed text", None) == [{"op": "delete", "text": "Removed text"}]
    assert compute_text_diff("Same", "Same") == [{"op": "equal", "text": "Same"}]


def test_compute_field_changes_skips_unchanged_fields():
    before = {"title": "Fix bug", "priority": "p2", "assignee_id": 1}
    candidate = {"title": "Fix bug", "priority": "p1", "assignee_id": None}

    changed, old_vals, new_vals = compute_field_changes(before, candidate)

    assert changed == {"priority": "p1", "assignee_id": None}
    assert old_vals == {"priority": "p2", "assignee_id": 1}
    assert new_vals == {"priority": "p1", "assignee_id": None}


# ---------------------------------------------------------------------------
# Integration tests — ticket edit audit log & /history endpoint
# ---------------------------------------------------------------------------


def test_description_edit_saves_old_new_actor_and_diff(
    client: TestClient,
    admin_headers: dict[str, str],
    project_id: int,
):
    old_desc = "Must keep the audit log. Not tested yet."
    new_desc = "Could keep the audit log. Tested."

    create_resp = client.post(
        "/api/v1/tickets/",
        json={
            "title": "Audit log requirement",
            "description": old_desc,
            "project_id": project_id,
            "priority": "p1",
        },
        headers=admin_headers,
    )
    assert create_resp.status_code == 201
    ticket_id = create_resp.json()["id"]

    # Send unchanged title + changed description (as UI forms often do)
    update_resp = client.put(
        f"/api/v1/tickets/{ticket_id}",
        json={"title": "Audit log requirement", "description": new_desc},
        headers=admin_headers,
    )
    assert update_resp.status_code == 200
    assert update_resp.json()["description"] == new_desc

    # Verify structured history endpoint
    hist_resp = client.get(f"/api/v1/tickets/{ticket_id}/history")
    assert hist_resp.status_code == 200
    body = hist_resp.json()
    assert body["ticket_id"] == ticket_id
    assert body["pagination"]["total"] == 2  # created + updated

    latest = body["data"][0]
    assert latest["event_type"] == "ticket.updated"
    assert latest["actor_name"] == "alice"
    assert latest["actor_type"] == "user"
    assert latest["agent_id"] is None
    assert "alice" in latest["summary"]

    # Raw JSON old_value / new_value contain ONLY the changed field
    assert json.loads(latest["old_value"]) == {"description": old_desc}
    assert json.loads(latest["new_value"]) == {"description": new_desc}

    # Structured diff highlights the exact wording change
    assert len(latest["changes"]) == 1
    change = latest["changes"][0]
    assert change["field"] == "description"
    assert change["old_value"] == old_desc
    assert change["new_value"] == new_desc
    assert change["old_recorded"] is True
    assert any(s["op"] == "delete" and "Must" in s["text"] for s in change["diff"])
    assert any(s["op"] == "insert" and "Could" in s["text"] for s in change["diff"])


def test_agent_edit_attributes_agent_id_and_display_name(
    client: TestClient,
    admin_headers: dict[str, str],
    agent_info: dict,
    project_id: int,
):
    create_resp = client.post(
        "/api/v1/tickets/",
        json={"title": "Initial title", "project_id": project_id},
        headers=admin_headers,
    )
    ticket_id = create_resp.json()["id"]

    agent_headers = {"Authorization": f"Bearer {agent_info['api_key']}"}
    update_resp = client.put(
        f"/api/v1/tickets/{ticket_id}",
        json={"title": "Refined title", "priority": "p0"},
        headers=agent_headers,
    )
    assert update_resp.status_code == 200

    hist_resp = client.get(f"/api/v1/tickets/{ticket_id}/history")
    assert hist_resp.status_code == 200
    latest = hist_resp.json()["data"][0]

    assert latest["actor_name"] == "Rahul"
    assert latest["actor_type"] == "agent"
    assert latest["agent_id"] == agent_info["id"]
    changed_fields = {c["field"]: c for c in latest["changes"]}
    assert set(changed_fields.keys()) == {"title", "priority"}
    assert changed_fields["title"]["old_value"] == "Initial title"
    assert changed_fields["title"]["new_value"] == "Refined title"
    assert changed_fields["title"]["diff"] is not None
    assert changed_fields["priority"]["old_value"] == "p2"
    assert changed_fields["priority"]["new_value"] == "p0"


def test_noop_put_does_not_add_spurious_history_and_empty_put_is_422(
    client: TestClient,
    admin_headers: dict[str, str],
    project_id: int,
):
    create_resp = client.post(
        "/api/v1/tickets/",
        json={"title": "Stable ticket", "priority": "p2", "project_id": project_id},
        headers=admin_headers,
    )
    ticket_id = create_resp.json()["id"]

    # Empty JSON body -> 422 No fields to update
    empty_resp = client.put(
        f"/api/v1/tickets/{ticket_id}",
        json={},
        headers=admin_headers,
    )
    assert empty_resp.status_code == 422
    assert "No fields to update" in empty_resp.json()["detail"]

    # Sending identical values -> 200 OK, no new activity row
    noop_resp = client.put(
        f"/api/v1/tickets/{ticket_id}",
        json={"title": "Stable ticket", "priority": "p2"},
        headers=admin_headers,
    )
    assert noop_resp.status_code == 200

    hist = client.get(f"/api/v1/tickets/{ticket_id}/history").json()
    assert hist["pagination"]["total"] == 1
    assert hist["data"][0]["event_type"] == "ticket.created"


# ---------------------------------------------------------------------------
# Integration tests — unassigning and clearing nullable fields
# ---------------------------------------------------------------------------


def test_unassign_ticket_with_null_and_empty_string(
    client: TestClient,
    admin_headers: dict[str, str],
    agent_info: dict,
    project_id: int,
):
    create_resp = client.post(
        "/api/v1/tickets/",
        json={
            "title": "Assigned task",
            "project_id": project_id,
            "assignee_id": agent_info["id"],
        },
        headers=admin_headers,
    )
    assert create_resp.status_code == 201
    ticket_id = create_resp.json()["id"]
    assert create_resp.json()["assignee_id"] == agent_info["id"]

    # Unassign via explicit null
    unassign_resp = client.put(
        f"/api/v1/tickets/{ticket_id}",
        json={"assignee_id": None},
        headers=admin_headers,
    )
    assert unassign_resp.status_code == 200
    assert unassign_resp.json()["assignee_id"] is None

    # Check history resolved human-readable names ("Rahul" -> "Unassigned")
    hist = client.get(f"/api/v1/tickets/{ticket_id}/history").json()
    latest = hist["data"][0]
    assert latest["changes"][0]["field"] == "assignee_id"
    assert latest["changes"][0]["old_value"] == agent_info["id"]
    assert latest["changes"][0]["new_value"] is None
    assert latest["changes"][0]["old_display"] == "Rahul"
    assert latest["changes"][0]["new_display"] == "Unassigned"

    # Re-assign, then unassign via empty string ""
    reassign = client.put(
        f"/api/v1/tickets/{ticket_id}",
        json={"assignee_id": agent_info["id"]},
        headers=admin_headers,
    )
    assert reassign.status_code == 200
    assert reassign.json()["assignee_id"] == agent_info["id"]

    unassign_empty = client.put(
        f"/api/v1/tickets/{ticket_id}",
        json={"assignee_id": ""},
        headers=admin_headers,
    )
    assert unassign_empty.status_code == 200
    assert unassign_empty.json()["assignee_id"] is None


def test_clear_sprint_parent_and_description_and_validate_references(
    client: TestClient,
    admin_headers: dict[str, str],
    project_id: int,
    sprint_id: int,
):
    parent_resp = client.post(
        "/api/v1/tickets/",
        json={"title": "Parent ticket", "project_id": project_id},
        headers=admin_headers,
    )
    parent_id = parent_resp.json()["id"]

    child_resp = client.post(
        "/api/v1/tickets/",
        json={
            "title": "Child ticket",
            "description": "Original notes",
            "project_id": project_id,
            "sprint_id": sprint_id,
            "parent_id": parent_id,
        },
        headers=admin_headers,
    )
    child_id = child_resp.json()["id"]

    # Reject invalid references cleanly
    assert client.put(
        f"/api/v1/tickets/{child_id}",
        json={"assignee_id": 99999},
        headers=admin_headers,
    ).status_code == 404
    assert client.put(
        f"/api/v1/tickets/{child_id}",
        json={"sprint_id": 99999},
        headers=admin_headers,
    ).status_code == 404
    assert client.put(
        f"/api/v1/tickets/{child_id}",
        json={"parent_id": child_id},
        headers=admin_headers,
    ).status_code == 422
    assert client.put(
        f"/api/v1/tickets/{child_id}",
        json={"title": "   "},
        headers=admin_headers,
    ).status_code == 422

    # Clear sprint_id, parent_id, and description in one update
    clear_resp = client.put(
        f"/api/v1/tickets/{child_id}",
        json={"sprint_id": None, "parent_id": "", "description": None},
        headers=admin_headers,
    )
    assert clear_resp.status_code == 200
    data = clear_resp.json()
    assert data["sprint_id"] is None
    assert data["parent_id"] is None
    assert data["description"] is None

    hist = client.get(f"/api/v1/tickets/{child_id}/history").json()
    changes = {c["field"]: c for c in hist["data"][0]["changes"]}
    assert changes["sprint_id"]["old_display"] == "Sprint 1"
    assert changes["sprint_id"]["new_display"] == "No sprint"
    assert changes["parent_id"]["old_display"] == f"#{parent_id}"
    assert changes["parent_id"]["new_display"] == "None"
    assert changes["description"]["old_value"] == "Original notes"
    assert changes["description"]["new_value"] is None


def test_bulk_assign_can_unassign_and_logs_history(
    client: TestClient,
    admin_headers: dict[str, str],
    agent_info: dict,
    project_id: int,
):
    t1 = client.post(
        "/api/v1/tickets/",
        json={"title": "Bulk 1", "project_id": project_id, "assignee_id": agent_info["id"]},
        headers=admin_headers,
    ).json()["id"]
    t2 = client.post(
        "/api/v1/tickets/",
        json={"title": "Bulk 2", "project_id": project_id, "assignee_id": agent_info["id"]},
        headers=admin_headers,
    ).json()["id"]

    resp = client.post(
        "/api/v1/tickets/bulk/assign",
        json={"ticket_ids": [t1, t2], "assignee_id": None},
        headers=admin_headers,
    )
    assert resp.status_code == 200
    assert resp.json() == {"updated": 2, "assignee_id": None}

    for tid in (t1, t2):
        assert client.get(f"/api/v1/tickets/{tid}").json()["assignee_id"] is None
        hist = client.get(f"/api/v1/tickets/{tid}/history").json()
        assert hist["data"][0]["actor_name"] == "alice"
        assert hist["data"][0]["changes"][0]["old_display"] == "Rahul"
        assert hist["data"][0]["changes"][0]["new_display"] == "Unassigned"


# ---------------------------------------------------------------------------
# Backwards compatibility, activity feed filters & DB migration
# ---------------------------------------------------------------------------


def test_history_handles_legacy_activity_rows_gracefully(
    client: TestClient,
    admin_headers: dict[str, str],
    project_id: int,
    test_db_path: Path,
):
    ticket_id = client.post(
        "/api/v1/tickets/",
        json={"title": "Legacy ticket", "project_id": project_id},
        headers=admin_headers,
    ).json()["id"]

    # Insert a pre-fix legacy row (old_value=None, Python dict repr in new_value)
    conn = sqlite3.connect(str(test_db_path))
    conn.execute(
        "INSERT INTO activity_log "
        "(event_type, entity_type, entity_id, agent_id, project_id, old_value, new_value, summary) "
        "VALUES (?, ?, ?, NULL, ?, NULL, ?, ?)",
        (
            "ticket.updated",
            "ticket",
            ticket_id,
            project_id,
            "{'description': 'Legacy new text'}",
            f"Ticket #{ticket_id} updated",
        ),
    )
    conn.commit()
    conn.close()

    resp = client.get(f"/api/v1/tickets/{ticket_id}/history")
    assert resp.status_code == 200
    legacy = resp.json()["data"][0]
    assert legacy["changes"][0]["field"] == "description"
    assert legacy["changes"][0]["old_recorded"] is False
    assert legacy["changes"][0]["old_display"] == "(not recorded)"
    assert legacy["changes"][0]["new_value"] == "Legacy new text"


def test_activity_endpoint_filters_by_entity_and_returns_actor_name(
    client: TestClient,
    admin_headers: dict[str, str],
    project_id: int,
):
    t1 = client.post(
        "/api/v1/tickets/",
        json={"title": "Ticket A", "project_id": project_id},
        headers=admin_headers,
    ).json()["id"]
    t2 = client.post(
        "/api/v1/tickets/",
        json={"title": "Ticket B", "project_id": project_id},
        headers=admin_headers,
    ).json()["id"]

    client.put(
        f"/api/v1/tickets/{t1}",
        json={"description": "Edited A"},
        headers=admin_headers,
    )

    resp = client.get(
        "/api/v1/activity/",
        params={"entity_type": "ticket", "entity_id": t1, "event_type": "ticket.updated"},
    )
    assert resp.status_code == 200
    rows = resp.json()["data"]
    assert len(rows) == 1
    assert rows[0]["entity_id"] == t1
    assert rows[0]["actor_name"] == "alice"
    assert t2 != rows[0]["entity_id"]


def test_init_db_migrates_existing_db_without_actor_name_column(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    db_file = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_file))
    # Simulate an older database whose activity_log lacks actor_name
    conn.execute(
        """
        CREATE TABLE activity_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            entity_id INTEGER NOT NULL,
            agent_id INTEGER,
            project_id INTEGER,
            old_value TEXT,
            new_value TEXT,
            summary TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
        """
    )
    conn.execute(
        "INSERT INTO activity_log (event_type, entity_type, entity_id, summary) "
        "VALUES ('ticket.created', 'ticket', 1, 'Existing row')"
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("DB_PATH", str(db_file))
    monkeypatch.setattr(database, "DB_PATH", str(db_file))

    asyncio.run(database.init_db())

    conn = sqlite3.connect(str(db_file))
    cols = {row[1] for row in conn.execute("PRAGMA table_info(activity_log)").fetchall()}
    existing = conn.execute("SELECT summary, actor_name FROM activity_log").fetchall()
    conn.close()

    assert "actor_name" in cols
    assert existing == [("Existing row", None)]


def test_status_transition_records_actor_and_missing_ticket_returns_404(
    client: TestClient,
    admin_headers: dict[str, str],
    agent_info: dict,
    project_id: int,
):
    assert client.get("/api/v1/tickets/999999/history").status_code == 404

    ticket_id = client.post(
        "/api/v1/tickets/",
        json={"title": "Lifecycle audit", "project_id": project_id},
        headers=admin_headers,
    ).json()["id"]

    agent_headers = {"Authorization": f"Bearer {agent_info['api_key']}"}
    start_resp = client.post(f"/api/v1/tickets/{ticket_id}/start", headers=agent_headers)
    assert start_resp.status_code == 200

    hist = client.get(f"/api/v1/tickets/{ticket_id}/history").json()
    latest = hist["data"][0]
    assert latest["event_type"] == "ticket.in_progress"
    assert latest["actor_name"] == "Rahul"
    assert latest["actor_type"] == "agent"
    assert latest["changes"] == [
        {
            "field": "status",
            "old_value": "todo",
            "new_value": "in_progress",
            "old_display": "todo",
            "new_display": "in_progress",
            "old_recorded": True,
            "diff": None,
        }
    ]


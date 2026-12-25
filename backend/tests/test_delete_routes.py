"""Deleting is admin-only on every route, and never erases the activity log."""

from __future__ import annotations

import inspect
import re

import pytest
from fastapi.routing import APIRoute

from app.routing import API_ROUTES

# route -> (table it deletes from, how a bulk body names the ids)
DELETE_ROUTES = {
    "DELETE /api/v1/agent-types/{type_id}": ("agent_types", None),
    "DELETE /api/v1/auth/users/{user_id}": ("admin_users", None),
    "DELETE /api/v1/hooks/{webhook_id}": ("webhooks", None),
    "DELETE /api/v1/projects/{project_id}": ("projects", None),
    "DELETE /api/v1/sprints/{sprint_id}": ("sprints", None),
    "DELETE /api/v1/teams/{team_id}": ("teams", None),
    "DELETE /api/v1/tickets/{ticket_id}": ("tickets", None),
    "POST /api/v1/agents/bulk/delete": ("agents", "agent_ids"),
    "POST /api/v1/projects/bulk/delete": ("projects", "ids"),
    "POST /api/v1/sprints/bulk/delete": ("sprints", "sprint_ids"),
    "POST /api/v1/teams/bulk/delete": ("teams", "team_ids"),
    "POST /api/v1/tickets/bulk/delete": ("tickets", "ticket_ids"),
}
DELETING_CODE = re.compile(r"DELETE FROM|\b(log_deletion|delete_tickets|delete_sprints)\(")
ENTITY_TYPES = {
    "agent_types": "agent_type",
    "admin_users": "user",
    "webhooks": "webhook",
    "projects": "project",
    "sprints": "sprint",
    "teams": "team",
    "tickets": "ticket",
    "agents": "agent",
}


def seed(board, table):
    """Insert one deletable row and return its id."""
    fields = {
        "agent_types": {"name": "Doomed", "slug": "doomed"},
        "admin_users": {"username": "Doomed", "password_hash": "x", "role": "viewer"},
        "webhooks": {"url": "https://example.test/secret-token", "description": "Doomed"},
        "projects": {"name": "Doomed", "slug": "doomed"},
        "sprints": {"name": "Doomed", "project_id": board.project_id},
        "teams": {"name": "Doomed", "slug": "doomed"},
        "tickets": {"title": "Doomed", "project_id": board.project_id},
        "agents": {"name": "doomed", "display_name": "Doomed"},
    }[table]
    return board.insert(table, **fields)


def call(client, route, row_id, headers):
    method, path = route.split(" ")
    ids_field = DELETE_ROUTES[route][1]
    body = {ids_field: [row_id]} if ids_field else None
    return client.request(method, re.sub(r"{\w+}", str(row_id), path), json=body, headers=headers)


def exists(board, table, row_id):
    return bool(board.rows(f"SELECT 1 FROM {table} WHERE id = ?", row_id))


def test_every_delete_route_is_covered():
    """A new delete route must be added above, so the checks below apply to it."""
    found = set()
    for config in API_ROUTES:
        for route in config.router.routes:
            if not isinstance(route, APIRoute):
                continue
            for method in route.methods:
                if (
                    method == "DELETE"
                    or "delete" in route.path
                    or DELETING_CODE.search(inspect.getsource(route.endpoint))
                ):
                    found.add(f"{method} {config.prefix}{route.path}")
    assert found == set(DELETE_ROUTES)


@pytest.mark.parametrize("route", DELETE_ROUTES)
@pytest.mark.parametrize(
    "caller, expected", [("anonymous", 401), ("agent", 401), ("viewer", 403), ("lead", 403)]
)
def test_only_admins_can_delete(client, board, route, caller, expected):
    table = DELETE_ROUTES[route][0]
    row_id = seed(board, table)

    response = call(client, route, row_id, board.auth[caller])

    assert response.status_code == expected
    assert exists(board, table, row_id)
    assert board.rows("SELECT * FROM activity_log") == []


@pytest.mark.parametrize("route", DELETE_ROUTES)
def test_admin_delete_keeps_history_and_records_who(client, board, route):
    table = DELETE_ROUTES[route][0]
    entity_type = ENTITY_TYPES[table]
    row_id = seed(board, table)
    board.insert(
        "activity_log", event_type=f"{entity_type}.created", entity_type=entity_type,
        entity_id=row_id, summary="earlier event",
        project_id=row_id if table == "projects" else board.project_id,
    )

    response = call(client, route, row_id, board.auth["admin"])

    assert response.status_code in (200, 204), response.text
    assert not exists(board, table, row_id)
    log = board.rows(
        "SELECT event_type, summary FROM activity_log "
        "WHERE entity_type = ? AND entity_id = ? ORDER BY id",
        entity_type, row_id,
    )
    assert [e["event_type"] for e in log] == [f"{entity_type}.created", f"{entity_type}.deleted"]
    admin_id = board.rows("SELECT id FROM admin_users WHERE username = 'admin-user'")[0]["id"]
    assert log[1]["summary"].endswith(f"deleted by admin #{admin_id}")
    # The feed needs no login, so it must not show login names or webhook details.
    assert ("Doomed" in log[1]["summary"]) == (entity_type not in ("user", "webhook"))
    assert "admin-user" not in log[1]["summary"]


@pytest.mark.parametrize(
    "path, body",
    [
        ("/api/v1/sprints/bulk/delete", lambda b, sprint: {"sprint_ids": [sprint]}),
        ("/api/v1/projects/bulk/delete", lambda b, sprint: {"ids": [b.project_id]}),
    ],
)
def test_deleting_a_container_records_each_ticket(client, board, path, body):
    sprint = board.insert("sprints", name="S1", project_id=board.project_id)
    tickets = [
        board.insert("tickets", title=f"T{n}", project_id=board.project_id, sprint_id=sprint)
        for n in range(2)
    ]
    board.insert("comments", ticket_id=tickets[0], author_id=board.agent_id, body="hi")
    session = board.insert("agent_sessions", session_id="s", ticket_id=tickets[0])
    board.insert("tool_usage_log", session_id=session, ticket_id=tickets[0], tool_name="Read")

    response = client.post(path, json=body(board, sprint), headers=board.auth["admin"])

    assert response.status_code in (200, 204), response.text
    for table in ("tickets", "sprints", "comments", "agent_sessions", "tool_usage_log"):
        assert board.rows(f"SELECT * FROM {table}") == [], table
    log = board.rows("SELECT entity_id FROM activity_log WHERE event_type = 'ticket.deleted'")
    assert [e["entity_id"] for e in log] == tickets
    assert len(board.rows("SELECT 1 FROM activity_log WHERE event_type = 'sprint.deleted'")) == 1


def test_bulk_delete_counts_and_logs_only_real_rows(client, board):
    ticket = seed(board, "tickets")

    response = client.post(
        "/api/v1/tickets/bulk/delete",
        json={"ticket_ids": [ticket, ticket, 9999]},
        headers=board.auth["admin"],
    )

    assert response.json() == {"deleted": 1}
    log = board.rows("SELECT entity_id FROM activity_log")
    assert log == [{"entity_id": ticket}]


def test_deleted_ticket_history_is_still_served(client, board):
    ticket = client.post(
        "/api/v1/tickets/",
        json={"title": "Audit me", "project_id": board.project_id},
        headers=board.auth["agent"],
    ).json()["id"]
    client.delete(f"/api/v1/tickets/{ticket}", headers=board.auth["admin"])

    feed = client.get("/api/v1/activity/", params={"project_id": board.project_id}).json()["data"]

    assert {e["event_type"] for e in feed} == {"ticket.created", "ticket.deleted"}


def test_active_sprint_blocks_bulk_delete_without_side_effects(client, board):
    active = board.insert("sprints", name="Live", project_id=board.project_id, status="active")
    planned = seed(board, "sprints")

    response = client.post(
        "/api/v1/sprints/bulk/delete",
        json={"sprint_ids": [planned, active]},
        headers=board.auth["admin"],
    )

    assert response.status_code == 422
    assert exists(board, "sprints", planned) and exists(board, "sprints", active)
    assert board.rows("SELECT * FROM activity_log") == []

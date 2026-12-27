"""Call every route that changes data as every kind of caller."""

from __future__ import annotations

import re

import pytest

from app.main import app
from app.middleware.auth import hash_api_key
from app.routing import API_ROUTES
from tests.conftest import API_KEY, OTHER_API_KEY
from tests.route_access import CALLERS, ROUTE_ACCESS

WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def write_routes() -> set[tuple[str, str]]:
    """Every (method, path) that changes data, read from the app's own routers."""
    found = set()
    sources = [(app.router, "")] + [(r.router, r.prefix) for r in API_ROUTES]
    for router, prefix in sources:
        for route in router.routes:
            for method in WRITE_METHODS & set(getattr(route, "methods", None) or ()):
                found.add((method, prefix + route.path))
    return found


def test_every_write_route_is_in_the_table():
    routes = write_routes()
    assert routes - set(ROUTE_ACCESS) == set(), "decide who may call these in route_access.py"
    assert set(ROUTE_ACCESS) - routes == set(), "these routes no longer exist"


def test_route_list_matches_the_running_app():
    """Guards write_routes() itself: a router mounted elsewhere must not be missed."""
    served = {
        (method.upper(), path)
        for path, operations in app.openapi()["paths"].items()
        for method in operations
        if method.upper() in WRITE_METHODS
    }
    assert served <= write_routes()


@pytest.mark.parametrize("caller", CALLERS)
@pytest.mark.parametrize(
    ("method", "path"), sorted(ROUTE_ACCESS), ids=lambda value: value.removeprefix("/api/v1")
)
def test_access(client, board, method, path, caller):
    url = path.replace("{agent_id}", str(board.agent_id))
    url = re.sub(r"\{\w+\}", "999999", url)

    response = client.request(method, url, headers=board.auth[caller], json={})

    if caller in ROUTE_ACCESS[method, path]:
        # The empty body may still be rejected (404, 422), but not the caller.
        # Login answers 401 for a wrong password; an empty body never gets there.
        assert response.status_code not in (401, 403), response.text
        assert response.status_code < 500, response.text
    else:
        expected = {401} if caller in ("anonymous", "bad_token") else {401, 403}
        assert response.status_code in expected, response.text


# ---------------------------------------------------------------------------
# Agent keys
# ---------------------------------------------------------------------------


def key_hash(board, agent_id):
    return board.rows("SELECT api_key_hash FROM agents WHERE id = ?", agent_id)[0]["api_key_hash"]


def last_activity(board, event_type):
    return board.rows(
        "SELECT * FROM activity_log WHERE event_type = ? ORDER BY id DESC LIMIT 1", event_type
    )[0]


@pytest.mark.parametrize("caller", ["other_agent", "lead", "viewer"])
def test_refused_rotation_leaves_the_key_working(client, board, caller):
    url = f"/api/v1/agents/{board.agent_id}/rotate-key"
    response = client.post(url, headers=board.auth[caller])

    assert response.status_code == 403
    assert "api_key" not in response.json()
    assert key_hash(board, board.agent_id) == hash_api_key(API_KEY)
    assert board.rows("SELECT id FROM activity_log") == []


def test_agent_rotates_its_own_key(client, board):
    url = f"/api/v1/agents/{board.agent_id}/rotate-key"
    new_key = client.post(url, headers=board.auth["agent"]).json()["api_key"]

    # The old key is dead, the new one works, and the other agent is untouched.
    heartbeat = f"/api/v1/agents/{board.agent_id}/heartbeat"
    assert client.post(heartbeat, headers=board.auth["agent"]).status_code == 401
    new_auth = {"Authorization": f"Bearer {new_key}"}
    assert client.post(heartbeat, headers=new_auth).status_code == 200
    assert key_hash(board, board.other_agent_id) == hash_api_key(OTHER_API_KEY)

    entry = last_activity(board, "agent.key_rotated")
    assert entry["agent_id"] == entry["entity_id"] == board.agent_id
    assert entry["summary"].endswith("by agent 'tester'")


def test_admin_rotation_is_logged_under_the_admin(client, board):
    url = f"/api/v1/agents/{board.agent_id}/rotate-key"
    assert client.post(url, headers=board.auth["admin"]).status_code == 200

    entry = last_activity(board, "agent.key_rotated")
    assert entry["entity_id"] == board.agent_id
    assert entry["agent_id"] is None
    assert entry["summary"].endswith("by admin 'admin-user'")


def test_registration_and_edits_name_the_caller(client, board):
    response = client.post(
        "/api/v1/agents/register",
        headers=board.auth["agent"],
        json={"name": "newbie", "display_name": "Newbie"},
    )
    assert response.status_code == 201
    entry = last_activity(board, "agent.created")
    assert entry["agent_id"] == board.agent_id
    assert entry["summary"] == "Agent 'Newbie' registered by agent 'tester'"

    response = client.put(
        f"/api/v1/agents/{board.agent_id}", headers=board.auth["lead"], json={"status": "idle"}
    )
    assert response.status_code == 200
    entry = last_activity(board, "agent.updated")
    assert entry["agent_id"] is None
    assert entry["summary"].endswith("by lead 'lead-user'")


# ---------------------------------------------------------------------------
# The public GitHub route is protected by its signature
# ---------------------------------------------------------------------------


def test_github_webhook_needs_a_signature_when_a_secret_is_set(client, monkeypatch):
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "test-secret")
    url = "/api/v1/webhooks/github"
    assert client.post(url, json={}).status_code == 401
    bad = {"X-Hub-Signature-256": "sha256=0"}
    assert client.post(url, json={}, headers=bad).status_code == 401

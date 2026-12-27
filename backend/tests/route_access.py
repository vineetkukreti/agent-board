"""Who may call each route that changes data.

``test_route_access.py`` reads the POST, PUT, PATCH and DELETE routes from the
app itself and fails if one is missing here, so a new route needs a decision
about who may call it. It then calls each route as every kind of caller.

In a path with ``{agent_id}``, "agent" is the agent the path names and
"other_agent" is a different one.
"""

from __future__ import annotations

CALLERS = ("anonymous", "bad_token", "viewer", "lead", "admin", "agent", "other_agent")

PUBLIC = frozenset(CALLERS)
ADMIN = frozenset({"admin"})
ADMIN_OR_LEAD = ADMIN | {"lead"}
# Any agent may report for another: the hooks and the watcher use one shared key.
CONTRIBUTOR = ADMIN_OR_LEAD | {"agent", "other_agent"}
OWN_AGENT_OR_ADMIN = ADMIN | {"agent"}
OWN_AGENT_ADMIN_OR_LEAD = ADMIN_OR_LEAD | {"agent"}

ROUTE_ACCESS: dict[tuple[str, str], frozenset[str]] = {
    # Checked by password, "no users yet" and webhook signature instead.
    ("POST", "/api/v1/auth/login"): PUBLIC,
    ("POST", "/api/v1/auth/logout"): PUBLIC,
    ("POST", "/api/v1/auth/setup"): PUBLIC,
    ("POST", "/api/v1/webhooks/github"): PUBLIC,

    ("POST", "/api/v1/auth/users"): ADMIN,
    ("PUT", "/api/v1/auth/users/{user_id}"): ADMIN,
    ("DELETE", "/api/v1/auth/users/{user_id}"): ADMIN,

    ("POST", "/api/v1/agents/register"): CONTRIBUTOR,
    ("PUT", "/api/v1/agents/{agent_id}"): OWN_AGENT_ADMIN_OR_LEAD,
    ("POST", "/api/v1/agents/{agent_id}/heartbeat"): CONTRIBUTOR,
    ("POST", "/api/v1/agents/{agent_id}/rotate-key"): OWN_AGENT_OR_ADMIN,
    ("POST", "/api/v1/agents/bulk/delete"): ADMIN,

    ("POST", "/api/v1/agent-types/"): ADMIN_OR_LEAD,
    ("PUT", "/api/v1/agent-types/{type_id}"): ADMIN_OR_LEAD,
    ("DELETE", "/api/v1/agent-types/{type_id}"): ADMIN,

    ("POST", "/api/v1/teams/"): ADMIN_OR_LEAD,
    ("PUT", "/api/v1/teams/{team_id}"): ADMIN_OR_LEAD,
    ("DELETE", "/api/v1/teams/{team_id}"): ADMIN,
    ("POST", "/api/v1/teams/bulk/delete"): ADMIN,

    ("POST", "/api/v1/projects/"): CONTRIBUTOR,
    ("PUT", "/api/v1/projects/{project_id}"): CONTRIBUTOR,
    ("DELETE", "/api/v1/projects/{project_id}"): ADMIN,
    ("POST", "/api/v1/projects/bulk/delete"): ADMIN,

    ("POST", "/api/v1/tickets/"): CONTRIBUTOR,
    ("PUT", "/api/v1/tickets/{ticket_id}"): CONTRIBUTOR,
    ("DELETE", "/api/v1/tickets/{ticket_id}"): ADMIN,
    ("POST", "/api/v1/tickets/{ticket_id}/start"): CONTRIBUTOR,
    ("POST", "/api/v1/tickets/{ticket_id}/block"): CONTRIBUTOR,
    ("POST", "/api/v1/tickets/{ticket_id}/unblock"): CONTRIBUTOR,
    ("POST", "/api/v1/tickets/{ticket_id}/review"): CONTRIBUTOR,
    ("POST", "/api/v1/tickets/{ticket_id}/done"): CONTRIBUTOR,
    ("POST", "/api/v1/tickets/{ticket_id}/comments"): CONTRIBUTOR,
    ("POST", "/api/v1/tickets/{ticket_id}/blockers"): CONTRIBUTOR,
    ("PUT", "/api/v1/tickets/{ticket_id}/blockers/{blocker_id}/resolve"): CONTRIBUTOR,
    ("POST", "/api/v1/tickets/bulk/assign"): CONTRIBUTOR,
    ("POST", "/api/v1/tickets/bulk/status"): CONTRIBUTOR,
    ("POST", "/api/v1/tickets/bulk/delete"): ADMIN,

    ("POST", "/api/v1/sprints/"): CONTRIBUTOR,
    ("PUT", "/api/v1/sprints/{sprint_id}"): CONTRIBUTOR,
    ("DELETE", "/api/v1/sprints/{sprint_id}"): ADMIN,
    ("POST", "/api/v1/sprints/{sprint_id}/activate"): CONTRIBUTOR,
    ("POST", "/api/v1/sprints/{sprint_id}/complete"): CONTRIBUTOR,
    ("POST", "/api/v1/sprints/{sprint_id}/snapshot"): CONTRIBUTOR,
    ("POST", "/api/v1/sprints/bulk/delete"): ADMIN,

    ("POST", "/api/v1/standups/"): CONTRIBUTOR,

    ("POST", "/api/v1/tracking/auto-register"): CONTRIBUTOR,
    ("POST", "/api/v1/tracking/sessions/{session_id}/end"): CONTRIBUTOR,
    ("POST", "/api/v1/tracking/tool-usage"): CONTRIBUTOR,

    # A webhook sends board events to any URL, and /test makes the server call one.
    ("POST", "/api/v1/hooks/"): ADMIN,
    ("PUT", "/api/v1/hooks/{webhook_id}"): ADMIN,
    ("DELETE", "/api/v1/hooks/{webhook_id}"): ADMIN,
    ("POST", "/api/v1/hooks/test"): ADMIN,
}

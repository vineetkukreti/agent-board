"""The documented commands work, and a failed command never looks like success."""

from __future__ import annotations

import json

import pytest

SPRINT = """# Demo Sprint

## Sprint Meta
| Field | Value |
|-------|-------|
| Start Date | 2026-04-01 |
| End Date | 2026-04-14 |

## North Star
**"Ship it"**

### P0 -- Critical
| ID | Title | Description | Squad | Size | Dependencies | Status |
|----|-------|-------------|-------|------|--------------|--------|
| {id} | Fix the bug | Description here | Lead: tester | M | None | TODO |
"""


@pytest.fixture
def sprint_file(tmp_path):
    def write(ticket_id="TASK-001"):
        project = tmp_path / "demo"
        project.mkdir()
        path = project / "SPRINT_1.md"
        path.write_text(SPRINT.format(id=ticket_id))
        return path

    return write


# --- options -----------------------------------------------------------------


@pytest.mark.parametrize("args", [
    ("my-tickets", "--agent", "tester", "--json"),   # the form used in the docs
    ("--agent", "tester", "--json", "my-tickets"),
    ("--agent", "tester", "my-tickets", "--json"),
    ("--agent", "nobody", "my-tickets", "--agent", "tester", "--json"),
])
def test_global_options_work_before_and_after_the_subcommand(cli, board, args):
    board.insert("tickets", title="Mine", project_id=board.project_id, assignee_id=board.agent_id)
    result = cli(*args)
    assert result.returncode == 0, result.stderr
    assert [t["title"] for t in json.loads(result.stdout)] == ["Mine"]


def test_url_and_key_work_after_the_subcommand(cli, board, dead_url):
    result = cli("create", "--title", "T", "--project", "demo",
                 "--url", board.url, "--api-key", "test-agent-key", url=dead_url, key="wrong")
    assert result.returncode == 0, result.stderr
    assert board.rows("SELECT title FROM tickets") == [{"title": "T"}]


# --- tickets -----------------------------------------------------------------


def test_ticket_lifecycle(cli, board):
    created = cli("create", "--title", "Fix bug", "--project", "demo", "--priority", "p1",
                  "--agent", "tester", "--json")
    ticket_id = json.loads(created.stdout)["id"]
    assert cli("start", ticket_id).returncode == 0
    assert cli("done", ticket_id, "--summary", "Fixed & verified").returncode == 0
    assert board.rows("SELECT status, priority, assignee_id, close_summary FROM tickets") == [
        {"status": "done", "priority": "p1", "assignee_id": board.agent_id, "close_summary": "Fixed & verified"}
    ]


def test_my_tickets_tells_no_tickets_from_no_answer(cli, dead_url):
    empty = cli("my-tickets", "--agent", "tester")
    assert (empty.returncode, empty.stdout.strip()) == (0, "No tickets assigned.")

    for failed in (cli("my-tickets", "--agent", "tester", url=dead_url),
                   cli("my-tickets", "--agent", "tester", "--json", url=dead_url),
                   cli("my-tickets", "--agent", "nobody")):
        assert failed.returncode == 1
        assert failed.stdout == ""
        assert "Failed to list tickets" in failed.stderr


def test_failures_say_why(cli, board):
    todo = board.insert("tickets", title="T", project_id=board.project_id)
    for args, reason in [
        (("done", todo), "Cannot transition"),
        (("start", 999999), "not found"),
        (("create", "--title", "T", "--project", "nope"), "Project 'nope' not found"),
    ]:
        result = cli(*args)
        assert result.returncode == 1
        error = [line for line in result.stderr.splitlines() if line.startswith("Error:")]
        assert len(error) == 1 and reason in error[0]


# --- sprints -----------------------------------------------------------------


def test_sprint_counts_more_than_one_page_of_tickets(cli, board):
    sprint = board.insert("sprints", name="Big", project_id=board.project_id)
    for i in range(205):
        board.insert("tickets", title=f"T{i}", project_id=board.project_id, sprint_id=sprint,
                     status="done" if i < 41 else "todo")
    result = cli("sprint", sprint)
    assert result.returncode == 0, result.stderr
    assert "205 total" in result.stdout
    assert "20%" in result.stdout and "41 done" in result.stdout


def test_sprint_list_filters_and_rejects_unknown_projects(cli, board):
    other = board.insert("projects", name="Other", slug="other")
    board.insert("sprints", name="Ours", project_id=board.project_id)
    board.insert("sprints", name="Theirs", project_id=other)

    ours = cli("sprint-list", "--project", "demo")
    assert "Ours" in ours.stdout and "Theirs" not in ours.stdout

    typo = cli("sprint-list", "--project", "dmeo")  # used to list every project's sprints
    assert typo.returncode == 1 and typo.stdout == ""
    assert "Project 'dmeo' not found" in typo.stderr


def test_sprint_create_activates_even_with_json(cli, board):
    result = cli("sprint-create", "--name", "S1", "--project", "demo", "--activate", "--json")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["status"] == "active"
    assert board.rows("SELECT status FROM sprints") == [{"status": "active"}]


def test_sprint_create_reports_a_failed_activation(cli, board):
    board.insert("sprints", name="Running", project_id=board.project_id, status="active")
    result = cli("sprint-create", "--name", "S2", "--project", "demo", "--activate")
    assert result.returncode == 1
    assert "created but not activated" in result.stderr
    assert board.rows("SELECT status FROM sprints WHERE name = 'S2'") == [{"status": "planning"}]


def test_sprint_create_does_not_blame_the_project_when_the_board_is_down(cli, dead_url):
    result = cli("sprint-create", "--name", "S", "--project", "demo", url=dead_url)
    assert result.returncode == 1
    assert "Failed to fetch projects" in result.stderr and "not found" not in result.stderr


# --- sprint ingest -----------------------------------------------------------


def test_sprint_ingest_uses_the_given_board_and_key(cli, board, sprint_file):
    result = cli("sprint-ingest", sprint_file(), "--activate")
    assert result.returncode == 0, result.stdout + result.stderr
    assert board.rows("SELECT name, status, project_id FROM sprints") == [
        {"name": "Demo Sprint", "status": "active", "project_id": board.project_id}]
    assert board.rows("SELECT title, priority, assignee_id FROM tickets") == [
        {"title": "[TASK-001] Fix the bug", "priority": "p0", "assignee_id": board.agent_id}]


def test_sprint_ingest_fails_when_the_board_refuses(cli, board, sprint_file, dead_url):
    path = sprint_file()
    assert cli("sprint-ingest", path, url=dead_url).returncode == 1
    assert cli("sprint-ingest", path, key="wrong").returncode == 1
    assert board.rows("SELECT id FROM sprints") == []


def test_sprint_ingest_fails_when_activation_fails(cli, board, sprint_file):
    board.insert("sprints", name="Running", project_id=board.project_id, status="active")
    result = cli("sprint-ingest", sprint_file(), "--activate")
    assert result.returncode == 1
    assert "ERROR activating sprint" in result.stdout
    assert "ready on the board" not in result.stdout


def test_sprint_ingest_does_not_create_an_empty_sprint(cli, board, sprint_file):
    result = cli("sprint-ingest", sprint_file("T1"))
    assert result.returncode == 1
    assert "No tickets found" in result.stderr
    assert board.rows("SELECT id FROM sprints") == []


def test_sprint_ingest_json_and_dry_run_only_parse(cli, board, sprint_file):
    path = sprint_file()
    parsed = cli("sprint-ingest", path, "--json")
    assert len(json.loads(parsed.stdout)["tickets"]) == 1
    assert "nothing was created" in parsed.stderr
    assert cli("sprint-ingest", path, "--dry-run").returncode == 0
    assert board.rows("SELECT id FROM sprints") == []

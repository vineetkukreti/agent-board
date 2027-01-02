"""Sprint file parsing, and repeated ingests against the real API on a throwaway database."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "backend")]

import agent_watcher  # noqa: E402
import ingest_sprint  # noqa: E402

HEADER = """| ID | Title | Description | Squad | Size | Dependencies | Status |
|----|-------|-------------|-------|------|--------------|--------|
"""


def row(task_id, title="Build it", squad="Lead: asha. Executor: ravi"):
    return f"| {task_id} | {title} | Details | {squad} | M | None | TODO |\n"


def plan(*rows, name="Sprint 1", priority="### P0 -- Critical"):
    return f"# {name}\n\n## Sprint Backlog\n{priority}\n{HEADER}{''.join(rows)}"


@pytest.fixture
def parse(tmp_path):
    def run(text):
        path = tmp_path / "SPRINT_TEST.md"
        path.write_text(text, encoding="utf-8")
        return ingest_sprint.parse_sprint_md(str(path))

    return run


def ids(data):
    return [t["external_id"] for t in data["tickets"]]


# ── Parsing ──────────────────────────────────────────────────────────────────


def test_this_repos_own_sprint_file_is_read_completely():
    data = ingest_sprint.parse_sprint_md(str(ROOT / "SPRINT_COMPETITIVE.md"))
    assert ids(data) == [f"T{n}" for n in range(1, 10)]
    assert [t["priority"] for t in data["tickets"]] == ["p0"] * 3 + ["p1"] * 3 + ["p2"] * 3
    assert data["tickets"][0]["assignee_name"] == "rahul"
    assert data["warnings"] == []


def test_format_documented_in_claude_md(parse):
    template = (ROOT / "CLAUDE.md").read_text(encoding="utf-8").split("```markdown\n")[1].split("```")[0]
    data = parse(template)
    assert (data["name"], data["goal"]) == ("Sprint Name", "The goal of this sprint")
    assert (data["start_date"], data["end_date"]) == ("2026-04-01", "2026-04-14")
    ticket = data["tickets"][0]
    assert (ticket["title"], ticket["priority"], ticket["lead"], ticket["assignee_name"]) == (
        "[TASK-001] Fix the bug", "p0", "agent", "agent2")


@pytest.mark.parametrize("task_id", ["T1", "TASK-001", "FE-2a", "1.2", "**T1**", "`T1`"])
def test_id_styles(parse, task_id):
    assert ids(parse(plan(row(task_id)))) == [task_id.strip("*`")]


@pytest.mark.parametrize("heading, expected", [
    ("### P3 -- Later", "p3"), ("## P1", "p1"), ("### Product notes", "p2"),
])
def test_priority_comes_from_the_heading(parse, heading, expected):
    assert parse(plan(row("T1"), priority=heading))["tickets"][0]["priority"] == expected


def test_multi_word_cells_do_not_drop_the_row(parse):
    line = "| T1 | Title | Details | Lead: asha | M (2 days) | T2, T3 | IN PROGRESS |\n"
    assert "Size: m (2 days)\nDependencies: T2, T3" in parse(plan(line))["tickets"][0]["description"]


def test_columns_can_be_reordered_and_optional_ones_left_out(parse):
    data = parse("# S\n| Title | Squad | ID |\n|---|:-:|---|\n| Fix login | Lead: asha | T1 |\n")
    assert (data["tickets"][0]["title"], data["tickets"][0]["assignee_name"]) == ("[T1] Fix login", "asha")


@pytest.mark.parametrize("squad, lead, assignee", [
    ("Lead: data-eng. Executor: qa-lead", "data-eng", "qa-lead"),
    ("**Lead:** @Asha", "asha", "asha"),
    ("TBD", "", ""),
    ("Lead: TBD. Executor: none", "", ""),
])
def test_squad(parse, squad, lead, assignee):
    ticket = parse(plan(row("T1", squad=squad)))["tickets"][0]
    assert (ticket["lead"], ticket["assignee_name"]) == (lead, assignee)


@pytest.mark.parametrize("cell", [r"Accept a \| b", "Accept `a | b`"])
def test_pipe_inside_a_cell(parse, cell):
    data = parse(plan(row("T1", title=cell)))
    assert data["tickets"][0]["title"] == "[T1] " + cell.replace("\\|", "|")
    assert data["tickets"][0]["assignee_name"] == "ravi"


def test_unreadable_rows_are_reported_not_dropped_silently(parse):
    data = parse(plan(row("T1"), row("TBD"), row("T3", title="a | b"), row("T4", title="")))
    assert ids(data) == ["T1"]
    assert [w.split(":")[0] for w in data["warnings"]] == ["line 8", "line 9", "line 10"]


def test_other_tables_and_code_blocks_are_not_tickets(parse):
    data = parse(
        plan(row("T1"))
        + "\n## File Map\n| Task | Files |\n|---|---|\n| T1 | `a.py` |\n"
        + "\n## Risks\n| ID | Title | Owner |\n|---|---|---|\n| R1 | Delay | asha |\n"
        + "\n```\n" + HEADER + row("T9") + "```\n"
    )
    assert ids(data) == ["T1"]
    assert data["warnings"] == []


def test_day_plan_is_still_read(parse):
    data = parse("# S\n### Day 1\n| Time | Agent | Task | What |\n|---|---|---|---|\n"
                 "| AM | Asha | T1 | Start |\n| PM | Asha | T1 | Finish |\n| EOD | Ravi | — | Review |\n")
    assert ids(data) == ["T1", "T1"]


def test_name_falls_back_to_the_file_name(parse):
    assert parse(HEADER + row("T1"))["name"] == "SPRINT_TEST"


# ── Ingesting ────────────────────────────────────────────────────────────────


@pytest.fixture
def board(tmp_path, monkeypatch):
    """The real API on an empty database, reachable through ingest_sprint.api."""
    db_path = tmp_path / "board.db"
    monkeypatch.setenv("DB_PATH", str(db_path))
    from app import database
    from app.main import app

    monkeypatch.setattr(database, "DB_PATH", str(db_path))
    with TestClient(app) as client:
        conn = sqlite3.connect(db_path, isolation_level=None, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("INSERT INTO agents (name, display_name, api_key_hash) VALUES ('hook', 'Hook', ?)",
                     [hashlib.sha256(b"test-key").hexdigest()])
        fail = set()  # (method, path prefix) pairs that should answer 500

        def api(method, path, body=None):
            if any(method == m and path.startswith(p) for m, p in fail):
                return 500, {"detail": "simulated failure"}
            r = client.request(method, f"/api/v1{path}", json=body,
                               headers={"Authorization": "Bearer test-key"})
            return r.status_code, r.json()

        monkeypatch.setattr(ingest_sprint, "api", api)
        monkeypatch.setattr(agent_watcher, "sprint_api", api)

        project = tmp_path / "demo"
        project.mkdir()
        path = project / "SPRINT_1.md"

        def ingest(text, *flags):
            """Run the script as the hook does. Returns its exit status."""
            path.write_text(text, encoding="utf-8")
            monkeypatch.setattr(sys, "argv", ["ingest_sprint.py", str(path), *flags])
            try:
                ingest_sprint.main()
            except SystemExit as e:
                return e.code
            return 0

        def rows(sql, *params):
            return [dict(r) for r in conn.execute(sql, params)]

        def titles():
            return [r["title"] for r in rows("SELECT title FROM tickets WHERE title LIKE '[%' ORDER BY id")]

        yield SimpleNamespace(conn=conn, fail=fail, file=path, ingest=ingest, rows=rows, titles=titles)
        conn.close()


def test_saving_the_same_file_again_changes_nothing(board):
    text = plan(row("T1"), row("T2"))
    assert board.ingest(text, "--activate") == 0
    board.conn.execute("UPDATE tickets SET status = 'in_progress' WHERE title LIKE '[T1]%'")
    before = board.rows("SELECT * FROM tickets ORDER BY id"), board.rows("SELECT * FROM sprints")
    assert before[1][0]["status"] == "active"

    assert board.ingest(text, "--activate") == 0
    assert (board.rows("SELECT * FROM tickets ORDER BY id"), board.rows("SELECT * FROM sprints")) == before


def test_new_agents_are_registered_and_assigned(board):
    assert board.ingest(plan(row("T1", squad="Lead: data-eng"), row("T2", squad="Lead: hook"), row("T3", squad="TBD"))) == 0
    assert board.rows("""SELECT t.title, a.name, a.status FROM tickets t
                         LEFT JOIN agents a ON a.id = t.assignee_id ORDER BY t.id""") == [
        {"title": "[T1] Build it", "name": "data-eng", "status": "idle"},
        {"title": "[T2] Build it", "name": "hook", "status": "idle"},
        {"title": "[T3] Build it", "name": None, "status": None},
    ]


def test_a_row_added_later_joins_the_same_sprint(board):
    board.ingest(plan(row("T1")))
    assert board.ingest(plan(row("T1", title="Reworded"), row("T2"))) == 0
    assert board.titles() == ["[T1] Build it", "[T2] Build it"]
    assert len(board.rows("SELECT id FROM sprints")) == 1


def test_renamed_or_moved_tickets_are_not_created_again(board):
    text = plan(row("T1"), row("T2"))
    board.ingest(text)
    board.conn.execute("UPDATE tickets SET title = 'Renamed by hand' WHERE title LIKE '[T1]%'")
    board.conn.execute("UPDATE tickets SET sprint_id = NULL WHERE title LIKE '[T2]%'")
    count = len(board.rows("SELECT id FROM tickets"))
    assert board.ingest(text) == 0
    assert len(board.rows("SELECT id FROM tickets")) == count


def test_tickets_from_before_this_metadata_are_recognised(board):
    text = plan(row("T1"))
    board.ingest(text)
    board.conn.execute("UPDATE tickets SET metadata = '{}'")
    board.ingest(text)
    assert board.titles() == ["[T1] Build it"]


def test_same_task_ids_in_another_sprint_are_separate(board):
    board.ingest(plan(row("T1")))
    board.ingest(plan(row("T1"), name="Sprint 2"))
    assert board.titles() == ["[T1] Build it"] * 2
    assert [s["name"] for s in board.rows("SELECT name FROM sprints ORDER BY id")] == ["Sprint 1", "Sprint 2"]


def test_more_than_one_page_of_tickets(board):
    text = plan(*[row(f"T{n}", squad="TBD") for n in range(1, 206)])
    board.ingest(text)
    board.ingest(text)
    assert len(board.titles()) == 205


def test_an_interrupted_ingest_is_completed_by_the_next_one(board):
    text = plan(row("T1"), row("T2"))
    board.fail.add(("POST", "/tickets/"))
    board.ingest(text)
    assert board.titles() == []
    board.fail.clear()
    assert board.ingest(text) == 0
    assert len(board.titles()) == 2
    assert len(board.rows("SELECT id FROM sprints")) == 1


@pytest.mark.parametrize("path", ["/sprints/", "/tickets/"])
def test_nothing_is_created_when_the_board_cannot_be_read(board, path):
    board.ingest(plan(row("T1")))
    board.fail.add(("GET", path))
    assert board.ingest(plan(row("T1"), row("T2"))) == 1
    assert board.titles() == ["[T1] Build it"]


def test_a_finished_sprint_is_not_extended(board, capsys):
    board.ingest(plan(row("T1")))
    board.conn.execute("UPDATE sprints SET status = 'completed'")
    assert board.ingest(plan(row("T1"))) == 0
    assert board.ingest(plan(row("T1"), row("T2"))) == 1
    assert "already completed, so T2 was not added" in capsys.readouterr().out
    assert board.titles() == ["[T1] Build it"]


def test_a_file_without_tickets_creates_nothing(board, capsys):
    assert board.ingest("# Sprint 1\n\nStill thinking.\n", "--activate") == 1
    assert "No tickets found" in capsys.readouterr().out
    assert board.rows("SELECT id FROM sprints") == []


def test_watcher_and_hook_do_not_duplicate_each_other(board, monkeypatch):
    board.ingest(plan(row("T1")))
    project_id = board.rows("SELECT id FROM projects WHERE slug = 'demo'")[0]["id"]
    board.file.write_text(plan(row("T1"), row("T2")), encoding="utf-8")
    monkeypatch.setattr(agent_watcher, "scan_project", lambda cwd: {
        "slug": "demo", "name": "demo", "tech_stack": [], "git": {}, "description": "",
        "sprint_files": [str(board.file)], "standups": []})
    monkeypatch.setattr(agent_watcher, "_find_or_create_project", lambda *a, **k: project_id)
    monkeypatch.setattr(agent_watcher, "_update_project_metadata", lambda *a, **k: None)
    monkeypatch.setattr(agent_watcher, "_resolve_agent_id", lambda *a: None)

    ingested = []
    for _ in range(2):  # the second round is a restarted watcher
        monkeypatch.setattr(agent_watcher, "_enriched_projects", set())
        monkeypatch.setattr(agent_watcher, "_ingested_sprints", set())
        ingested.append(agent_watcher.enrich_project("", "", str(board.file.parent))["sprints_ingested"])

    assert ingested == [1, 0]
    assert board.titles() == ["[T1] Build it", "[T2] Build it"]
    metadata = board.rows("SELECT metadata FROM tickets WHERE title LIKE '[T2]%'")[0]["metadata"]
    assert json.loads(metadata) == {"sprint_plan": "Sprint 1", "sprint_task_id": "T2"}


@pytest.mark.skipif(sys.platform == "win32", reason="flock is not available")
def test_a_second_process_waits_for_the_lock():
    code = f"import sys; sys.path.insert(0, {str(ROOT / 'tools')!r}); import ingest_sprint as i; i.acquire_ingest_lock()"
    with ingest_sprint.acquire_ingest_lock():
        other = subprocess.Popen([sys.executable, "-c", code])
        with pytest.raises(subprocess.TimeoutExpired):
            other.wait(timeout=1.5)
    assert other.wait(timeout=10) == 0

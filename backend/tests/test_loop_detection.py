"""Loop and step-budget detection, checked by replaying recorded trajectories.

The .jsonl files are synthetic. They use the buffer format track_tools.sh
writes, and go through the flush daemon's own conversion and the real API.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from app.services.loop_detection import action_key, find_cycle

TESTS = Path(__file__).parent
HOOKS = TESTS.parent.parent / "hooks"
sys.path.insert(0, str(HOOKS))

import flush_daemon  # noqa: E402
import setup_hooks  # noqa: E402

SESSION = "replay-session"
URL = "/api/v1/tracking"


@pytest.fixture(autouse=True)
def default_settings(monkeypatch):
    monkeypatch.delenv("LOOP_REPEAT_THRESHOLD", raising=False)
    monkeypatch.delenv("AGENT_STEP_BUDGET", raising=False)


@pytest.fixture
def session(board):
    """A running session on an in-progress ticket. Returns the ticket ID."""
    ticket_id = board.add_ticket("in_progress")
    board.conn.execute(
        "INSERT INTO agent_sessions (session_id, agent_id, ticket_id, project_id) VALUES (?, ?, ?, ?)",
        (SESSION, board.agent_id, ticket_id, board.project_id),
    )
    return ticket_id


def load(name):
    lines = (TESTS / "trajectories" / f"{name}.jsonl").read_text().splitlines()
    return [flush_daemon.to_event(json.loads(line)) for line in lines]


def send(client, events, batch=1):
    for i in range(0, len(events), batch):
        response = client.post(f"{URL}/tool-usage", json={"events": events[i:i + batch]})
        assert response.status_code == 201, response.text
    return response.json()


def alerts(client, **params):
    response = client.get(f"{URL}/alerts", params=params)
    assert response.status_code == 200, response.text
    return response.json()["data"]


# --- Trajectory replay ------------------------------------------------------

@pytest.mark.parametrize("batch", [1, 4, 100])
@pytest.mark.parametrize(
    "name, expected",
    [
        # (kind, steps, subagent, still active)
        ("healthy_run", []),
        ("retry_loop", [("loop", 5, "a1", True)]),
        ("cycle_then_recovers", [("loop", 6, "a1", False)]),
        ("parallel_agents", [("loop", 3, "a1", True)]),
    ],
)
def test_replay(client, board, session, name, expected, batch):
    events = load(name)
    send(client, events, batch)

    found = alerts(client, include_past=True)
    assert [(a["kind"], a["steps"], a["source_agent_id"], a["is_active"]) for a in found] == expected
    assert all(a["ticket_id"] == session for a in found)
    assert len(board.rows("SELECT id FROM tool_usage_log")) == len(events)
    # Advisory only: the ticket itself never moves.
    assert board.ticket(session)["status"] == "in_progress"


def test_alert_says_what_is_repeating_and_is_logged_once(client, board, session):
    send(client, load("retry_loop"))
    [alert] = alerts(client, ticket_id=session)
    assert alert["detail"] == "Possible loop: Bash `pytest tests/test_cart.py`"
    [entry] = board.rows("SELECT * FROM activity_log WHERE event_type = 'session.loop'")
    assert (entry["entity_type"], entry["entity_id"], entry["agent_id"]) == ("ticket", session, board.agent_id)


def test_loop_opens_on_the_third_repeat(client, session):
    events = load("retry_loop")
    send(client, events[:3])  # one read, two test runs
    assert alerts(client) == []
    send(client, events[3:4])
    assert len(alerts(client)) == 1


# --- Which alerts count as active -------------------------------------------

def test_ending_the_session_clears_its_alerts(client, session):
    send(client, load("retry_loop"))
    client.post(f"{URL}/sessions/{SESSION}/end", json={"status": "error"})
    assert alerts(client) == []
    assert len(alerts(client, include_past=True)) == 1


def test_late_events_of_a_finished_session_raise_nothing(client, session):
    client.post(f"{URL}/sessions/{SESSION}/end", json={"status": "completed"})
    send(client, load("retry_loop"))
    assert alerts(client, include_past=True) == []


def test_session_reused_for_a_new_ticket_starts_clean(client, board, session):
    events = load("retry_loop")
    send(client, events)
    other = board.add_ticket("in_progress")
    board.conn.execute("UPDATE agent_sessions SET ticket_id = ?", (other,))
    send(client, [{**events[-1], "tool_use_id": "toolu_next"}])
    assert alerts(client) == []


def test_ticket_filter(client, board, session):
    send(client, load("retry_loop"))
    assert len(alerts(client, ticket_id=session)) == 1
    assert alerts(client, ticket_id=board.add_ticket()) == []


def test_alerts_need_authentication(client):
    del client.headers["Authorization"]
    assert client.get(f"{URL}/alerts").status_code == 401


# --- Step budget and settings -----------------------------------------------

def test_step_budget(client, board, session, monkeypatch):
    monkeypatch.setenv("AGENT_STEP_BUDGET", "7")
    events = load("healthy_run")
    send(client, events[:7])
    assert alerts(client) == []
    send(client, events[7:])
    [alert] = alerts(client)
    assert (alert["kind"], alert["steps"]) == ("step_budget", 10)
    assert len(board.rows("SELECT id FROM activity_log WHERE event_type = 'session.step_budget'")) == 1


def test_step_budget_is_per_subagent(client, session, monkeypatch):
    monkeypatch.setenv("AGENT_STEP_BUDGET", "4")
    monkeypatch.setenv("LOOP_REPEAT_THRESHOLD", "0")
    send(client, load("parallel_agents"))  # 3 calls by a1, 4 by a2
    assert alerts(client) == []


def test_zero_turns_both_checks_off(client, session, monkeypatch):
    monkeypatch.setenv("AGENT_STEP_BUDGET", "0")
    monkeypatch.setenv("LOOP_REPEAT_THRESHOLD", "0")
    send(client, load("retry_loop"))
    assert alerts(client, include_past=True) == []


def test_invalid_setting_falls_back_to_the_default(client, session, monkeypatch):
    monkeypatch.setenv("LOOP_REPEAT_THRESHOLD", "three")
    send(client, load("retry_loop"))
    assert len(alerts(client)) == 1


# --- Repeated deliveries ----------------------------------------------------

def test_resent_batch_is_not_logged_twice(client, board, session):
    """The daemon re-sends a batch when the response is lost."""
    events = load("retry_loop")[:2]
    send(client, events, batch=2)
    # "logged" stays above zero, which the daemon reads as "delivered".
    assert send(client, events, batch=2) == {"logged": 2, "duplicates": 2}
    send(client, events, batch=2)
    assert len(board.rows("SELECT id FROM tool_usage_log")) == 2
    assert board.rows("SELECT error_count FROM ticket_metrics") == [{"error_count": 1}]
    assert alerts(client) == []


def test_calls_without_an_id_are_all_logged(client, board, session):
    event = {"session_id": SESSION, "tool_name": "Bash", "command": "ls"}
    assert send(client, [event, event], batch=2) == {"logged": 2, "duplicates": 0}


# --- Pure functions ---------------------------------------------------------

@pytest.mark.parametrize(
    "keys, expected",
    [
        ("AAA", 1),
        ("BAAA", 1),
        ("AA", None),
        ("AABA", None),
        ("ABABAB", 2),
        ("BABAB", None),
        ("ABCABCABC", 3),
        ("ABCDABCDABCD", None),  # longer than MAX_CYCLE
        ("", None),
    ],
)
def test_find_cycle(keys, expected):
    assert find_cycle(list(keys), 3) == expected


def test_unknown_actions_never_match():
    assert find_cycle([None, None, None], 3) is None


def test_action_key_needs_enough_to_compare():
    assert action_key("Edit") is None
    assert action_key("Bash", "x" * 200) is None  # may be cut off by the hook
    assert action_key("Bash", "ls") == "Bash:ls"
    assert action_key("Bash", "x" * 200, "abc") == "Bash#abc"


# --- Hooks ------------------------------------------------------------------

def run_hook(tmp_path, payload):
    """Run track_tools.sh on a payload; return the buffer lines so far."""
    buffer = tmp_path / "buffer.jsonl"
    subprocess.run(
        ["bash", str(HOOKS / "track_tools.sh")], input=json.dumps(payload), text=True, check=True,
        env={"PATH": "/usr/bin:/bin", "AGENT_BOARD_TOOL_BUFFER": str(buffer), "CLAUDE_CODE_SESSION_ID": "from-env"},
    )
    return [json.loads(line) for line in buffer.read_text().splitlines()] if buffer.exists() else []


def failed_bash(n, command="npm test"):
    return {
        "hook_event_name": "PostToolUseFailure", "session_id": SESSION, "agent_id": "a1",
        "tool_name": "Bash", "tool_use_id": f"toolu_{n}", "error": "Exit code 1",
        "tool_input": {"command": command, "description": f"Attempt {n}"},
    }


def test_failed_retries_go_from_hook_to_alert(client, session, tmp_path):
    for n in range(3):
        lines = run_hook(tmp_path, failed_bash(n))
    assert {line["session_id"] for line in lines} == {SESSION}
    events = [flush_daemon.to_event(line) for line in lines]
    assert all(e["is_error"] and e["error_message"] == "Exit code 1" for e in events)
    send(client, events)
    assert [a["steps"] for a in alerts(client)] == [3]


def test_hook_tells_long_commands_apart(tmp_path):
    run_hook(tmp_path, failed_bash(1, "x" * 200 + "1"))
    first, second = run_hook(tmp_path, failed_bash(2, "x" * 200 + "2"))
    assert first["command"] == second["command"]
    assert first["input_hash"] != second["input_hash"]


def test_hook_ignores_subagent_stop(tmp_path):
    payload = {"hook_event_name": "SubagentStop", "session_id": SESSION, "agent_id": "a1"}
    assert run_hook(tmp_path, payload) == []


def test_setup_adds_failure_hook_without_doubling_existing_ones():
    tools = setup_hooks.TOOLS_HOOK_ENTRY["hooks"][0]
    settings = {"hooks": {"PostToolUse": [{"matcher": "Edit|Write|Bash", "hooks": [tools]}]}}
    settings, _ = setup_hooks.merge_hooks(settings)
    matchers = [e["matcher"] for e in settings["hooks"]["PostToolUse"]]
    assert matchers == ["Edit|Write|Bash", "Agent"]
    assert settings["hooks"]["PostToolUseFailure"] == [setup_hooks.TOOLS_HOOK_ENTRY]
    assert setup_hooks.merge_hooks(settings)[1] == []


def test_setup_treats_agent_only_registration_as_missing_tool_hook():
    tools = setup_hooks.TOOLS_HOOK_ENTRY["hooks"][0]
    settings = {"hooks": {"PostToolUse": [{"matcher": "Agent", "hooks": [tools]}]}}
    settings, _ = setup_hooks.merge_hooks(settings)
    assert setup_hooks.TOOLS_HOOK_ENTRY in settings["hooks"]["PostToolUse"]


# --- Upgrading an existing database -----------------------------------------

def test_old_database_is_upgraded(db_path):
    from fastapi.testclient import TestClient

    from app.main import app

    old = sqlite3.connect(db_path)
    old.execute(
        """CREATE TABLE tool_usage_log (
               id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER, ticket_id INTEGER,
               agent_id INTEGER, tool_name TEXT NOT NULL, file_path TEXT, command TEXT,
               lines_added INTEGER DEFAULT 0, lines_removed INTEGER DEFAULT 0, duration_ms INTEGER,
               is_error INTEGER NOT NULL DEFAULT 0, error_message TEXT, input_tokens INTEGER DEFAULT 0,
               output_tokens INTEGER DEFAULT 0, metadata TEXT DEFAULT '{}',
               created_at TEXT NOT NULL DEFAULT (datetime('now')))"""
    )
    old.execute("INSERT INTO tool_usage_log (tool_name) VALUES ('Bash'), ('Edit')")
    old.commit()
    for _ in range(2):  # the second start must be a no-op
        with TestClient(app):
            pass
    assert old.execute("SELECT tool_name, input_hash, tool_use_id FROM tool_usage_log").fetchall() == [
        ("Bash", None, None), ("Edit", None, None),
    ]
    old.close()

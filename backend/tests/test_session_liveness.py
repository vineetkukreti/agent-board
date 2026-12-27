"""A working session must not be shown as finished, and a silent one not as working."""

from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app

BASE = "/api/v1/tracking"
OLD_DAEMON_SUMMARY = "Auto-closed: orphaned session"


@pytest.fixture
def start(client, board):
    def _start(session_id="s1"):
        resp = client.post(f"{BASE}/auto-register", json={
            "agent_name": "tester", "task_title": "Build it", "session_id": session_id,
            "cwd": "/synthetic/test-project",
        })
        assert resp.status_code == 201, resp.text
        return resp.json()["ticket_id"]

    return _start


@pytest.fixture
def send_event(client):
    def _send(session_id="s1"):
        resp = client.post(f"{BASE}/tool-usage", json={
            "events": [{"session_id": session_id, "tool_name": "Bash"}],
        })
        assert resp.status_code == 201, resp.text

    return _send


@pytest.fixture
def run_daemon_check(db_path, monkeypatch):
    path = Path(__file__).parents[2] / "hooks" / "flush_daemon.py"
    spec = importlib.util.spec_from_file_location("flush_daemon", path)
    daemon = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(daemon)
    monkeypatch.setattr(daemon, "DB_PATH", Path(db_path))
    errors = []
    monkeypatch.setattr(daemon, "log", lambda msg: errors.append(msg) if "error" in msg else None)

    def _run():
        daemon.mark_stale_agents()
        assert errors == []

    return _run


def age(board, session_id="s1", *, started, last_event):
    """Move a session's timestamps the given number of minutes into the past."""
    board.conn.execute(
        """UPDATE agent_sessions SET started_at = datetime('now', ?), last_event_at = datetime('now', ?)
           WHERE session_id = ?""",
        (f"-{started} minutes", f"-{last_event} minutes", session_id),
    )


def session_row(board, session_id="s1"):
    return board.rows("SELECT * FROM agent_sessions WHERE session_id = ?", session_id)[0]


def shown_status(client, session_id="s1"):
    sessions = client.get(f"{BASE}/sessions").json()["data"]
    return next(s["status"] for s in sessions if s["session_id"] == session_id)


def test_long_session_with_recent_events_stays_active(client, board, start, send_event, run_daemon_check):
    ticket_id = start()
    age(board, started=120, last_event=110)
    send_event()

    run_daemon_check()

    assert shown_status(client) == "active"
    assert session_row(board)["ended_at"] is None
    assert board.ticket(ticket_id)["status"] == "in_progress"


@pytest.mark.parametrize("silent_minutes, expected", [(58, "active"), (62, "lost_contact")])
def test_silence_decides_the_status(client, board, start, silent_minutes, expected):
    start()
    age(board, started=300, last_event=silent_minutes)

    assert shown_status(client) == expected


def test_lost_contact_is_reported_everywhere_and_never_as_an_ending(client, board, start, run_daemon_check):
    ticket_id = start("silent")
    start("working")
    age(board, "silent", started=120, last_event=90)
    run_daemon_check()

    def listed(status):
        resp = client.get(f"{BASE}/sessions", params={"status_filter": status})
        return [s["session_id"] for s in resp.json()["data"]]

    assert (listed("lost_contact"), listed("active"), listed("completed")) == (["silent"], ["working"], [])

    # The ticket view reads ticket_metrics first, which exists once usage was logged.
    board.conn.execute("INSERT INTO ticket_metrics (ticket_id) VALUES (?)", (ticket_id,))
    ticket_sessions = client.get(f"{BASE}/tickets/{ticket_id}/metrics").json()["sessions"]
    assert [s["status"] for s in ticket_sessions] == ["lost_contact"]

    recent = client.get(f"{BASE}/agents/{board.agent_id}/metrics").json()["recent_sessions"]
    assert {s["session_id"]: s["status"] for s in recent} == {"silent": "lost_contact", "working": "active"}

    overview = client.get(f"{BASE}/overview").json()
    assert (overview["active_sessions"], overview["lost_contact_sessions"]) == (1, 1)

    stored = session_row(board, "silent")
    assert (stored["status"], stored["ended_at"], stored["summary"]) == ("active", None, None)


def test_overview_counts_are_zero_without_sessions(client, board):
    overview = client.get(f"{BASE}/overview").json()
    assert (overview["active_sessions"], overview["lost_contact_sessions"]) == (0, 0)


def test_new_event_restores_a_lost_session(client, board, start, send_event):
    start()
    age(board, started=180, last_event=120)
    assert shown_status(client) == "lost_contact"

    send_event()

    assert shown_status(client) == "active"


def test_registering_again_restores_a_lost_session(client, board, start):
    start()
    age(board, started=180, last_event=120)

    start()

    assert shown_status(client) == "active"


def test_real_end_after_lost_contact_records_usage(client, board, start, run_daemon_check):
    ticket_id = start()
    age(board, started=180, last_event=120)
    run_daemon_check()

    resp = client.post(f"{BASE}/sessions/s1/end", json={"input_tokens": 1000, "summary": "Built it"})

    assert resp.status_code == 200
    assert shown_status(client) == "completed"
    assert session_row(board)["input_tokens"] == 1000
    metrics = board.rows("SELECT * FROM ticket_metrics WHERE ticket_id = ?", ticket_id)[0]
    assert (metrics["input_tokens"], metrics["session_count"]) == (1000, 1)
    assert board.ticket(ticket_id)["status"] == "done"


@pytest.mark.parametrize("end_status", ["completed", "error"])
def test_late_event_does_not_reopen_an_ended_session(client, board, start, send_event, end_status):
    start()
    client.post(f"{BASE}/sessions/s1/end", json={"status": end_status})
    board.conn.execute("UPDATE agents SET status = 'offline' WHERE id = ?", (board.agent_id,))

    send_event()

    assert shown_status(client) == end_status
    assert board.rows("SELECT status FROM agents WHERE id = ?", board.agent_id) == [{"status": "offline"}]
    assert len(board.rows("SELECT id FROM tool_usage_log")) == 1  # still logged


def test_events_keep_the_agent_online(board, start, send_event, run_daemon_check):
    """The daemon marks agents offline after 5 minutes; tool calls are signs of life."""
    def agent_status():
        return board.rows("SELECT status FROM agents WHERE id = ?", board.agent_id)[0]["status"]

    start()
    board.conn.execute("UPDATE agents SET last_seen_at = datetime('now', '-10 minutes')")
    run_daemon_check()
    assert agent_status() == "offline"

    send_event()
    run_daemon_check()

    assert agent_status() == "active"


def test_event_does_not_override_a_status_the_agent_chose(board, start, send_event):
    start()
    board.conn.execute("UPDATE agents SET status = 'blocked' WHERE id = ?", (board.agent_id,))

    send_event()

    assert board.rows("SELECT status FROM agents WHERE id = ?", board.agent_id) == [{"status": "blocked"}]


def test_upgrade_adds_last_event_and_undoes_false_endings(db_path):
    """A database from before this change: no last_event_at, sessions closed by the old daemon."""
    with TestClient(app):
        pass  # creates the current schema
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.execute("ALTER TABLE agent_sessions DROP COLUMN last_event_at")
    add = "INSERT INTO agent_sessions (id, session_id, status, summary, started_at, ended_at) VALUES (?, ?, ?, ?, ?, ?)"
    conn.executemany(add, [
        (1, "closed-by-daemon", "completed", OLD_DAEMON_SUMMARY, "2026-01-01 10:00:00", "2026-01-01 11:00:00"),
        (2, "really-ended", "completed", "Built it", "2026-01-01 10:00:00", "2026-01-01 10:30:00"),
    ])
    conn.executemany(
        "INSERT INTO tool_usage_log (session_id, tool_name, created_at) VALUES (1, 'Bash', ?)",
        [("2026-01-01 12:00:00",), ("2026-01-01 12:30:00",)],
    )

    for _ in range(2):  # a second start must change nothing
        with TestClient(app):
            pass
        rows = conn.execute(
            "SELECT session_id, status, summary, ended_at, last_event_at FROM agent_sessions ORDER BY id"
        ).fetchall()
        assert rows == [
            ("closed-by-daemon", "active", None, None, "2026-01-01 12:30:00"),
            ("really-ended", "completed", "Built it", "2026-01-01 10:30:00", "2026-01-01 10:00:00"),
        ]
    conn.close()

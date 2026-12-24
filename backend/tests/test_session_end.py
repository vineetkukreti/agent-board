"""Ending a session must count its tokens, cost and duration exactly once."""

from __future__ import annotations

import importlib.util
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

BASE = "/api/v1/tracking"
USAGE = {"input_tokens": 1_000_000, "output_tokens": 100_000, "cache_read_tokens": 500, "cache_write_tokens": 70}


@pytest.fixture
def start(client, board):
    def _start(session_id="s1", task="Build the thing"):
        resp = client.post(f"{BASE}/auto-register", json={
            "agent_name": "tester", "task_title": task, "session_id": session_id,
            "cwd": "/synthetic/test-project",
        })
        assert resp.status_code == 201, resp.text
        return resp.json()["ticket_id"]

    return _start


@pytest.fixture
def end(client):
    def _end(session_id="s1", **body):
        return client.post(f"{BASE}/sessions/{session_id}/end", json={**USAGE, **body})

    return _end


def session_row(board, session_id="s1"):
    return board.rows("SELECT * FROM agent_sessions WHERE session_id = ?", session_id)[0]


def metrics_row(board, ticket_id):
    return board.rows("SELECT * FROM ticket_metrics WHERE ticket_id = ?", ticket_id)[0]


def backdate(board, seconds, session_id="s1"):
    board.conn.execute(
        "UPDATE agent_sessions SET started_at = datetime('now', ?) WHERE session_id = ?",
        (f"-{seconds} seconds", session_id),
    )


def load_flush_daemon():
    path = Path(__file__).parents[2] / "hooks" / "flush_daemon.py"
    spec = importlib.util.spec_from_file_location("flush_daemon", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_first_end_records_usage_and_closes_ticket(board, start, end):
    ticket_id = start()
    backdate(board, 120)

    resp = end(summary="Built it")

    assert resp.status_code == 200
    assert resp.json()["already_ended"] is False
    session = session_row(board)
    assert (session["status"], session["summary"]) == ("completed", "Built it")
    metrics = metrics_row(board, ticket_id)
    assert {k: metrics[k] for k in USAGE} == USAGE
    assert metrics["session_count"] == 1
    assert metrics["total_cost_usd"] == pytest.approx(resp.json()["cost_usd"])
    assert 120 <= metrics["duration_seconds"] < 180
    assert board.ticket(ticket_id)["status"] == "done"


def test_repeat_end_changes_nothing_and_returns_stored_result(board, start, end):
    ticket_id = start()
    backdate(board, 120)
    first = end(summary="Built it").json()
    before = session_row(board), metrics_row(board, ticket_id), board.ticket(ticket_id)

    # Different numbers prove the stored result wins over the repeated request.
    repeat = end(summary="Again", status="error", input_tokens=9_000_000)

    assert repeat.status_code == 200
    assert repeat.json() == {**first, "already_ended": True}
    assert (session_row(board), metrics_row(board, ticket_id), board.ticket(ticket_id)) == before


def test_repeat_end_does_not_close_a_reopened_ticket(board, start, end):
    ticket_id = start()
    end()
    board.conn.execute("UPDATE tickets SET status = 'in_progress', closed_at = NULL WHERE id = ?", (ticket_id,))

    end()

    assert board.ticket(ticket_id)["status"] == "in_progress"


def test_only_the_first_end_is_broadcast(start, end, monkeypatch):
    sent = []

    async def record(event, data=None):
        sent.append(event)

    monkeypatch.setattr("app.routes.tracking.broadcast", record)
    start()
    end()
    end()

    assert sent.count("session.ended") == 1


def test_simultaneous_ends_count_once(board, start, end):
    ticket_id = start()

    with ThreadPoolExecutor(8) as pool:
        responses = list(pool.map(lambda _: end(), range(8)))

    assert [r.status_code for r in responses] == [200] * 8
    assert sum(not r.json()["already_ended"] for r in responses) == 1
    metrics = metrics_row(board, ticket_id)
    assert metrics["session_count"] == 1
    assert metrics["input_tokens"] == USAGE["input_tokens"]


def test_real_end_still_counts_once_after_daemon_auto_close(board, start, end, db_path, monkeypatch):
    """The flush daemon closes long sessions without usage; the agent reports it later."""
    ticket_id = start()
    backdate(board, 2 * 3600)
    daemon = load_flush_daemon()
    monkeypatch.setattr(daemon, "DB_PATH", Path(db_path))
    daemon.mark_stale_agents()
    assert session_row(board)["status"] == "completed"

    assert end().json()["already_ended"] is False
    assert end().json()["already_ended"] is True

    metrics = metrics_row(board, ticket_id)
    assert metrics["session_count"] == 1
    assert metrics["input_tokens"] == USAGE["input_tokens"]
    assert session_row(board)["input_tokens"] == USAGE["input_tokens"]


def test_reregistered_session_counts_as_a_new_run(board, start, end):
    """Registering an ended session ID again starts a new run, which can end too."""
    first_ticket = start(task="First run")
    backdate(board, 3600)
    end()

    second_ticket = start(task="Second run")
    reopened = session_row(board)
    assert (reopened["status"], reopened["ended_at"], reopened["summary"]) == ("active", None, None)
    assert end().json()["already_ended"] is False

    assert second_ticket != first_ticket
    assert metrics_row(board, first_ticket)["session_count"] == 1
    second = metrics_row(board, second_ticket)
    assert second["session_count"] == 1
    assert second["duration_seconds"] < 60  # not the hour that belongs to the first run


def test_reregistering_an_active_session_keeps_its_start_time(board, start):
    start(task="One")
    backdate(board, 600)
    started_at = session_row(board)["started_at"]

    start(task="Two")

    assert session_row(board)["started_at"] == started_at


@pytest.mark.parametrize("bad_status", ["active", "finished"])
def test_end_rejects_statuses_that_do_not_end_a_session(board, start, end, bad_status):
    ticket_id = start()

    assert end(status=bad_status).status_code == 422
    assert session_row(board)["status"] == "active"
    assert board.rows("SELECT * FROM ticket_metrics WHERE ticket_id = ?", ticket_id) == []


def test_error_end_records_usage_but_leaves_ticket_open(board, start, end):
    ticket_id = start()

    assert end(status="error").status_code == 200
    assert metrics_row(board, ticket_id)["session_count"] == 1
    assert board.ticket(ticket_id)["status"] == "in_progress"


def test_unknown_session_is_404(client, board, end):
    assert end("nope").status_code == 404

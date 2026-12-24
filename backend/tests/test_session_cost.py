"""Session cost through the API: what is stored, summed and shown."""

import asyncio
import json
import sqlite3

import pytest

from app import database

M = 1_000_000


def start(client, session_id="s1", **body):
    body = {"agent_name": "worker", "task_title": "Do it", "session_id": session_id,
            "cwd": "/nonexistent/demo-project", **body}
    r = client.post("/api/v1/tracking/auto-register", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def end(client, session_id="s1", **body):
    r = client.post(f"/api/v1/tracking/sessions/{session_id}/end", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def get(client, path):
    r = client.get(f"/api/v1{path}")
    assert r.status_code == 200, r.text
    return r.json()


def test_requests_are_priced_by_their_own_model(client, board):
    ids = start(client, model="claude-sonnet-4-6")
    result = end(client, requests=[
        {"model": "claude-opus-5-6", "input_tokens": M, "output_tokens": M},
        {"model": "claude-haiku-4-5", "input_tokens": M},
    ])
    assert result["cost_usd"] == 25  # 4 + 20 + 1
    session = board.rows("SELECT * FROM agent_sessions WHERE session_id='s1'")[0]
    assert session["input_tokens"] == 2 * M
    assert session["model"] == "claude-opus-5-6"
    assert [g["cost_usd"] for g in json.loads(session["cost_breakdown"])] == [24, 1]
    metrics = get(client, f"/tracking/tickets/{ids['ticket_id']}/metrics")
    assert (metrics["total_cost_usd"], metrics["unpriced_tokens"]) == (25, 0)


def test_unknown_model_is_flagged_everywhere_instead_of_guessed(client, board):
    ids = start(client)
    result = end(client, input_tokens=900, output_tokens=100)
    assert (result["cost_usd"], result["unpriced_tokens"]) == (None, 1000)
    assert board.rows("SELECT model FROM agents WHERE name='worker'") == [{"model": None}]

    ticket = get(client, f"/tracking/tickets/{ids['ticket_id']}/metrics")
    agent = get(client, f"/tracking/agents/{ids['agent_id']}/metrics")
    overview = get(client, "/tracking/overview")
    performance = get(client, f"/agents/{ids['agent_id']}/performance")
    for view in (ticket, agent, overview, overview["top_agents"][0], performance):
        assert view["unpriced_tokens"] == 1000
    assert overview["today"]["unpriced_tokens_today"] == 1000


def test_agent_that_switches_model_gets_the_new_price(client, board):
    start(client, "s1", model="claude-sonnet-4-6")
    assert end(client, "s1", input_tokens=M)["cost_usd"] == 3
    start(client, "s2", model="claude-opus-5-6")
    assert end(client, "s2", input_tokens=M)["cost_usd"] == 4
    assert board.rows("SELECT model FROM agents WHERE name='worker'") == [{"model": "claude-opus-5-6"}]


def test_running_session_keeps_its_model_when_the_agent_changes(client, board):
    start(client, "s1", model="claude-sonnet-4-6")
    start(client, "s2", model="claude-opus-5-6")
    assert end(client, "s1", input_tokens=M)["cost_usd"] == 3


def test_partly_priced_sessions_stay_out_of_cost_averages(client, board):
    ids = start(client, "s1", model="claude-sonnet-4-6")
    end(client, "s1", input_tokens=M)
    start(client, "s2")
    end(client, "s2", requests=[
        {"model": "claude-sonnet-4-6", "input_tokens": 1000}, {"model": "mystery", "input_tokens": M},
    ])
    performance = get(client, f"/agents/{ids['agent_id']}/performance")
    assert (performance["avg_cost"], performance["total_cost"]) == (3, 3.003)
    assert get(client, "/agents/leaderboard")["top_by_cost"][0]["avg_cost"] == 3


@pytest.mark.parametrize("body", [
    {"input_tokens": -1},
    {"requests": [{"cache_write_tokens": 1, "cache_write_1h_tokens": 2}]},
])
def test_impossible_counts_are_rejected(client, board, body):
    start(client)
    assert client.post("/api/v1/tracking/sessions/s1/end", json=body).status_code == 422


def test_existing_database_gains_the_new_columns(db_path):
    asyncio.run(database.init_db())
    with sqlite3.connect(db_path) as conn:
        for table, column, _ in database._ADDED_COLUMNS:
            conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        conn.execute("INSERT INTO agent_sessions (session_id, total_cost_usd) VALUES ('old', 1.5)")
    conn.close()
    asyncio.run(database.init_db())
    asyncio.run(database.init_db())  # and a second start is harmless
    conn = sqlite3.connect(db_path)
    row = conn.execute("SELECT total_cost_usd, unpriced_tokens, cost_breakdown FROM agent_sessions").fetchone()
    conn.close()
    assert row == (1.5, 0, None)

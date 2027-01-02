"""SDK calls never raise or hang, and last_error explains an empty result."""

from __future__ import annotations

import socket
import time

import agent_sdk
from agent_sdk import AgentBoard

from conftest import API_KEY


def sdk(url, name="tester", **kwargs):
    return AgentBoard(url=url, api_key=API_KEY, agent_name=name, **kwargs)


def test_last_error_describes_the_latest_call_only(board):
    b = sdk(board.url)
    assert b.start_ticket(999999) == {}
    assert "start_ticket(999999) failed (404)" in b.last_error
    assert b.heartbeat()
    assert b.last_error is None


def test_a_silent_board_times_out():
    with socket.socket() as s:  # accepts connections but never answers
        s.bind(("127.0.0.1", 0))
        s.listen()
        b = sdk(f"http://127.0.0.1:{s.getsockname()[1]}", timeout=0.3)
        started = time.monotonic()
        assert b.start_ticket(1) == {}
        assert time.monotonic() - started < 5
    assert "timed out" in b.last_error


def test_my_tickets_flags_an_incomplete_list(board, monkeypatch):
    for i in range(101):
        board.insert("tickets", title=f"T{i}", project_id=board.project_id, assignee_id=board.agent_id)
    b = sdk(board.url)
    assert len(b.get_my_tickets()) == 101
    assert b.last_error is None

    real = agent_sdk._http

    def second_page_fails(method, url, **kwargs):
        if "/tickets/" in url and kwargs["params"]["page"] == 2:
            return 500, {"detail": "boom"}
        return real(method, url, **kwargs)

    monkeypatch.setattr(agent_sdk, "_http", second_page_fails)
    assert len(b.get_my_tickets()) == 100
    assert "boom" in b.last_error


def test_create_ticket_without_a_registered_agent_says_it_is_unassigned(board):
    b = sdk(board.url, name="nobody")
    assert b.create_ticket("T", project="demo")["assignee_id"] is None
    assert "Agent 'nobody' not found" in b.last_error


def test_block_ticket_finds_a_blocking_agent_beyond_the_first_page(board):
    blocker = board.insert("agents", name="blocker", display_name="B", created_at="2020-01-01 00:00:00")
    for i in range(200):
        board.insert("agents", name=f"a{i}", display_name=f"A{i}")
    ticket = board.insert("tickets", title="T", project_id=board.project_id, status="in_progress")

    b = sdk(board.url)
    assert b.block_ticket(ticket, "waiting", blocked_by_agent="blocker")
    assert b.last_error is None
    assert board.rows("SELECT blocked_by_agent_id FROM blockers") == [{"blocked_by_agent_id": blocker}]

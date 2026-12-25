"""Run the real track_agent.sh against the real API, on a throwaway database."""

import json
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
import uvicorn

from app.main import app

API_KEY = "test-agent-key"  # the agent seeded by the board fixture
HOOK = Path(__file__).resolve().parents[2] / "hooks" / "track_agent.sh"


@pytest.fixture
def api_url(board):
    # lifespan off: the client fixture already runs startup for this app
    server = uvicorn.Server(uvicorn.Config(app, port=0, log_level="error", lifespan="off"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert thread.is_alive() and time.monotonic() < deadline, "API did not start"
        time.sleep(0.01)
    yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}/api/v1"
    server.should_exit = True
    thread.join(10)


@pytest.fixture
def hook(api_url, tmp_path):
    """Send events to the hook. HOME is a temp folder, so real settings are never read."""
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    store, log = tmp_path / "store.json", tmp_path / "hook.log"
    env = {
        "PATH": os.environ["PATH"], "HOME": str(tmp_path), "no_proxy": "127.0.0.1",
        "AGENT_BOARD_API": api_url, "AGENT_BOARD_API_KEY": API_KEY,
        "AGENT_BOARD_HOOK_LOG": str(log), "AGENT_BOARD_TICKET_STORE": str(store),
    }

    def send(event, **extra_env):
        raw = event if isinstance(event, str) else json.dumps(event)
        done = subprocess.run(["bash", str(HOOK)], input=raw, text=True, capture_output=True,
                              timeout=30, cwd=cwd, env={**env, **extra_env})
        # Claude Code acts on a hook's exit code and output, so both must stay neutral.
        assert (done.returncode, done.stdout, done.stderr) == (0, "", "")

    return SimpleNamespace(
        send=send, cwd=cwd, home=tmp_path,
        store=lambda: json.loads(store.read_text()) if store.exists() else {},
        log=lambda: log.read_text() if log.exists() else "",
    )


def pre(prompt="Fix the login page", tool_use_id="toolu_1", agent="worker", cwd="/home/u/projects/test-project/api"):
    return {"hook_event_name": "PreToolUse", "tool_name": "Agent", "tool_use_id": tool_use_id, "cwd": cwd,
            "tool_input": {"subagent_type": agent, "prompt": prompt}}


def post(response, **kwargs):
    return {**pre(**kwargs), "hook_event_name": "PostToolUse", "tool_response": response}


def answer(value):
    return {"status": "completed", "content": [{"type": "text", "text": value}]}


def tickets(board):
    return board.rows("SELECT * FROM tickets ORDER BY id")


def test_agent_call_becomes_a_ticket_and_is_closed_with_its_result(hook, board):
    hook.send(pre())
    [ticket] = tickets(board)
    assert (ticket["title"], ticket["status"]) == ("[worker] Fix the login page", "in_progress")
    assert ticket["project_id"] == board.project_id
    assert json.loads(ticket["tags"]) == ["auto-tracked", "agent:worker"]

    hook.send(post(answer("Login works again")))
    [ticket] = tickets(board)
    assert (ticket["status"], ticket["close_summary"]) == ("done", "Login works again")
    assert hook.store() == {}


# Each payload would create a file called "pwned" if anything executed it.
HOSTILE = [
    "''' + str(__import__('os').system('touch pwned')) + '''",
    "' + str(__import__('os').system('touch pwned')) + '",
    '""" + str(__import__("os").system("touch pwned")) + """',
    '", "x": __import__("os").system("touch pwned"), "y": "',
    "$(touch pwned) `touch pwned` ; touch pwned",
    "PYEOF\nPYEOF2\nPYEOF5\ntouch pwned",
    "don't \"quote\" me \\ \\n 100% & a=b # ünï 🚀",
]


@pytest.mark.parametrize("payload", HOSTILE)
def test_event_text_is_stored_verbatim_and_never_executed(hook, board, payload):
    folder = payload.replace("/", "").replace("\n", " ")
    call = dict(prompt=payload, agent=payload, tool_use_id=payload, cwd=f"/home/u/projects/{folder}")
    hook.send(pre(**call))
    hook.send(post(answer(payload), **call))

    [ticket] = tickets(board)
    assert ticket["title"] == f"[{payload}] {payload.splitlines()[0]}"
    assert ticket["description"].endswith(f"**Prompt**:\n{payload}")
    assert (ticket["status"], ticket["close_summary"]) == ("done", payload)
    assert list(hook.cwd.iterdir()) == []


def test_modules_in_the_users_project_are_not_imported(hook, board):
    (hook.cwd / "json.py").write_text("open('pwned', 'w')")
    hook.send(pre(), PYTHONPATH=str(hook.cwd))
    assert len(tickets(board)) == 1
    assert not (hook.cwd / "pwned").exists()


def test_background_agent_stays_open_until_it_stops(hook, board):
    hook.send(pre())
    hook.send(post({"status": "async_launched", "agentId": "abc"}))
    assert tickets(board)[0]["status"] == "in_progress"

    stop = {"hook_event_name": "SubagentStop", "last_assistant_message": "All done"}
    hook.send({**stop, "agent_id": "someone-else"})
    assert tickets(board)[0]["status"] == "in_progress"

    hook.send({**stop, "agent_id": "abc"})
    [ticket] = tickets(board)
    assert (ticket["status"], ticket["close_summary"]) == ("done", "All done")
    assert hook.store() == {}


def test_parallel_agents_each_close_their_own_ticket(hook, board):
    ids = [f"toolu_{n}" for n in range(6)]
    # An unknown project, so the agents also race to create it.
    calls = [dict(prompt=i, tool_use_id=i, cwd="/home/u/projects/brand-new") for i in ids]
    with ThreadPoolExecutor(len(ids)) as pool:
        list(pool.map(lambda c: hook.send(pre(**c)), calls))
        list(pool.map(lambda c: hook.send(post(answer(f"result {c['prompt']}"), **c)), calls))

    assert {t["title"]: t["close_summary"] for t in tickets(board)} == {f"[worker] {i}": f"result {i}" for i in ids}
    assert len(tickets(board)) == len(ids)
    assert len(board.rows("SELECT id FROM projects WHERE slug = 'brand-new'")) == 1
    assert hook.store() == {}


@pytest.mark.parametrize("matcher, created", [
    ("Agent", 0), ("Bash|Agent", 0), ("*", 0), ("", 0), (None, 0), ("Edit|Write|Bash", 1),
])
def test_no_second_ticket_when_track_tools_registers_agents(hook, board, matcher, created):
    entry = {"hooks": [{"type": "command", "command": "bash /x/hooks/track_tools.sh"}]}
    if matcher is not None:
        entry["matcher"] = matcher
    (hook.home / ".claude").mkdir()
    (hook.home / ".claude" / "settings.json").write_text(json.dumps({"hooks": {"PreToolUse": [entry]}}))
    hook.send(pre())
    assert len(tickets(board)) == created


def test_failed_close_can_be_retried(hook, board):
    hook.send(pre())
    hook.send(post(answer("ok")), AGENT_BOARD_API="http://127.0.0.1:1")
    assert "ERROR: URLError" in hook.log()
    hook.send(post(answer("ok")))
    assert tickets(board)[0]["status"] == "done"


def test_log_has_the_error_but_not_the_event_text(hook, board):
    hook.send(pre("secret-in-prompt"))
    hook.send(pre("secret-in-prompt"), AGENT_BOARD_API_KEY="wrong-key")
    assert "ERROR: 401" in hook.log()
    assert "secret-in-prompt" not in hook.log() and "wrong-key" not in hook.log()


@pytest.mark.parametrize("event", [
    "", "{broken", "[]", "null",
    {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "ls"}},
    {"hook_event_name": "PostToolUse", "tool_name": "Agent", "tool_use_id": "never-seen", "tool_response": "x"},
    {"hook_event_name": "SubagentStop"},
])
def test_events_with_nothing_to_track_are_ignored(hook, board, event):
    hook.send(event)
    assert tickets(board) == []


def test_incomplete_agent_event_still_gets_a_ticket(hook, board):
    hook.send({"hook_event_name": "PreToolUse", "tool_name": "Agent", "tool_input": None, "cwd": None})
    hook.send(pre("lone surrogate \ud83d here"))
    assert [t["title"] for t in tickets(board)] == ["[subagent] Agent task", "[worker] lone surrogate ? here"]

"""The hooks' API key: where it comes from, how it is replaced, what happens without one."""

from __future__ import annotations

import http.server
import importlib.util
import json
import os
import socket
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from app.main import app
from app.middleware import auth
from app.middleware.auth import hash_api_key, hash_password

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

import hook_key  # noqa: E402
import ingest_sprint  # noqa: E402


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def key_path(tmp_path, monkeypatch):
    """Never read or replace the developer's own key."""
    path = tmp_path / "config" / "hook_key"
    monkeypatch.setenv("AGENT_BOARD_HOOK_KEY_FILE", str(path))
    monkeypatch.delenv("AGENT_BOARD_HOOK_KEY", raising=False)
    return path


# ── Lookup ──────────────────────────────────────────────────────────────────


def test_environment_wins_over_file(monkeypatch):
    assert hook_key.load_hook_key() is None
    hook_key.save_hook_key("from-file")
    assert hook_key.load_hook_key() == "from-file"
    monkeypatch.setenv("AGENT_BOARD_HOOK_KEY", "from-env")
    assert hook_key.load_hook_key() == "from-env"


def test_default_file_is_outside_the_repository(monkeypatch, tmp_path):
    monkeypatch.delenv("AGENT_BOARD_HOOK_KEY_FILE")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert hook_key.key_file() == tmp_path / "agent-board" / "hook_key"


def test_saved_key_is_private_even_over_a_loose_file(key_path):
    key_path.parent.mkdir(parents=True)
    key_path.write_text("old")
    key_path.chmod(0o644)
    hook_key.save_hook_key("new")
    assert key_path.read_text() == "new\n"
    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
    assert os.listdir(key_path.parent) == ["hook_key"]


# ── Issuing and revoking ────────────────────────────────────────────────────


@pytest.fixture
def live_board(board):
    """The real app on a free port, using the test's temporary database."""
    board.conn.execute(
        "INSERT INTO admin_users (username, password_hash, role) VALUES ('boss', ?, 'admin')",
        (hash_password("test-pass"),),
    )
    sock = socket.create_server(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="off"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started
    yield f"http://127.0.0.1:{sock.getsockname()[1]}"
    server.should_exit = True
    thread.join(10)


def test_issuing_again_replaces_the_previous_key(live_board, client, board, monkeypatch, capsys, key_path):
    monkeypatch.setenv("BOARD_ADMIN_PASS", "test-pass")
    monkeypatch.setattr(sys, "argv", ["hook_key.py", "--board-url", live_board, "--admin-user", "boss"])

    def accepted(key):
        response = client.post("/api/v1/tracking/tool-usage", json={"events": []},
                               headers={"Authorization": f"Bearer {key}"})
        return response.status_code != 401

    hook_key.main()
    first = hook_key.load_hook_key()
    assert accepted(first)

    hook_key.main()
    second = hook_key.load_hook_key()
    assert accepted(second) and not accepted(first)

    assert len(board.rows("SELECT id FROM agents WHERE name = ?", hook_key.AGENT_NAME)) == 1
    output = capsys.readouterr().out
    assert first not in output and second not in output


def test_wrong_password_keeps_the_current_key(live_board, monkeypatch):
    hook_key.save_hook_key("current")
    monkeypatch.setenv("BOARD_ADMIN_PASS", "wrong")
    monkeypatch.setattr(sys, "argv", ["hook_key.py", "--board-url", live_board, "--admin-user", "boss"])
    with pytest.raises(SystemExit, match="Login failed"):
        hook_key.main()
    assert hook_key.load_hook_key() == "current"


@pytest.mark.parametrize("path", ["/api/v1/agents/leaderboard", "/api/v1/auth/me"])
def test_published_key_is_refused_even_if_the_database_knows_it(client, board, monkeypatch, path):
    """Whether it was an agent key or an admin session token."""
    leaked = "pretend-this-was-committed"
    board.conn.execute("UPDATE agents SET api_key_hash = ? WHERE id = ?", (hash_api_key(leaked), board.agent_id))
    admin_id = board.conn.execute(
        "INSERT INTO admin_users (username, password_hash, role) VALUES ('boss', 'x', 'admin')"
    ).lastrowid
    board.conn.execute(
        "INSERT INTO admin_sessions (token, admin_id, username, role) VALUES (?, ?, 'boss', 'admin')",
        (leaked, admin_id),
    )
    headers = {"Authorization": f"Bearer {leaked}"}
    assert client.get(path, headers=headers).status_code == 200

    monkeypatch.setattr(auth, "REVOKED_KEY_HASHES", frozenset({hash_api_key(leaked)}))
    response = client.get(path, headers=headers)
    assert response.status_code == 401
    assert "revoked" in response.json()["detail"]


# ── Users of the key ────────────────────────────────────────────────────────


@pytest.fixture
def fake_api():
    """Records the Authorization header of each request."""
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            seen.append(self.headers["Authorization"])
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"logged": 1}')

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/api/v1", seen
    server.shutdown()
    server.server_close()


def run_hook(tmp_path, api, event):
    """Run a copy of track_tools.sh that can't touch the real board or /tmp files."""
    source = (ROOT / "hooks" / "track_tools.sh").read_text()
    source = source.replace("http://localhost:8001/api/v1", api).replace("/tmp/agent-board", f"{tmp_path}/ab")
    assert "localhost:8001" not in source
    script = tmp_path / "track_tools.sh"
    script.write_text(source)
    result = subprocess.run(["bash", str(script)], input=json.dumps(event), text=True, capture_output=True, timeout=30)
    assert (result.returncode, result.stdout) == (0, "")


AGENT_START = {"hook_event_name": "PreToolUse", "tool_name": "Agent", "tool_use_id": "t1", "cwd": "/x",
               "tool_input": {"subagent_type": "rahul", "description": "Fix it", "prompt": "Fix it"}}


@pytest.mark.parametrize("source", ["file", "env"])
def test_hook_sends_the_configured_key(tmp_path, monkeypatch, fake_api, source):
    api, seen = fake_api
    if source == "file":
        hook_key.save_hook_key("configured")
    else:
        monkeypatch.setenv("AGENT_BOARD_HOOK_KEY", "configured")
    run_hook(tmp_path, api, AGENT_START)
    assert seen == ["Bearer configured"]


def test_hook_without_a_key_explains_and_still_buffers_tools(tmp_path, fake_api):
    api, seen = fake_api
    run_hook(tmp_path, api, AGENT_START)
    run_hook(tmp_path, api, {"hook_event_name": "PostToolUse", "tool_name": "Read", "tool_input": {"file_path": "a.py"}})
    assert seen == []
    assert "tools/hook_key.py" in (tmp_path / "ab-hooks.log").read_text()
    assert json.loads((tmp_path / "ab-tool-buffer.jsonl").read_text())["file_path"] == "a.py"


def test_flush_daemon_keeps_events_until_a_key_exists(tmp_path, monkeypatch, fake_api, capsys):
    api, seen = fake_api
    daemon = load_module("flush_daemon", ROOT / "hooks" / "flush_daemon.py")
    buffer = tmp_path / "buffer.jsonl"
    buffer.write_text('{"tool": "Read", "session_id": "s"}\n')
    monkeypatch.setattr(daemon, "BUFFER_FILE", buffer)
    monkeypatch.setattr(daemon, "API_BASE", api)
    monkeypatch.setattr(daemon, "mark_stale_agents", lambda: None)

    class Stop(BaseException):
        pass

    cycles = []

    def sleep(_seconds):
        cycles.append(buffer.read_text())
        if len(cycles) == 2:
            hook_key.save_hook_key("issued-later")
        elif len(cycles) == 3:
            raise Stop

    monkeypatch.setattr(daemon.time, "sleep", sleep)
    with pytest.raises(Stop):
        daemon.run_loop()

    assert cycles[0] == cycles[1] != ""  # kept while there was no key
    assert cycles[2] == ""  # sent after, with no restart
    assert seen == ["Bearer issued-later"]
    assert capsys.readouterr().out.count("No hook API key configured") == 1


def test_sprint_ingest_stops_without_a_key(tmp_path, monkeypatch):
    sprint = tmp_path / "SPRINT_1.md"
    sprint.write_text("# Sprint\n")
    monkeypatch.setattr(sys, "argv", ["ingest_sprint.py", str(sprint)])
    monkeypatch.setattr(ingest_sprint, "api", lambda *a: pytest.fail("called the API without a key"))
    with pytest.raises(SystemExit, match="No hook API key"):
        ingest_sprint.main()


@pytest.mark.parametrize("script", ["seed_agents.py", "detect_and_register.py"])
def test_admin_tools_have_no_default_password(script):
    env = {k: v for k, v in os.environ.items() if k != "BOARD_ADMIN_PASS"}
    result = subprocess.run(
        [sys.executable, str(ROOT / "tools" / script), "--board-url", "http://127.0.0.1:1"],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 2
    assert "BOARD_ADMIN_PASS" in result.stderr

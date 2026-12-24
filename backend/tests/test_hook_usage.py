"""The hook must report the subagent's real usage. Transcripts here are synthetic."""

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[2] / "hooks"
sys.path.insert(0, str(HOOKS))

from transcript_usage import read_requests, usage_for_event  # noqa: E402


def line(message_id, model="claude-opus-5-6", **usage):
    return json.dumps({"type": "assistant", "message": {"id": message_id, "model": model, "usage": usage}})


@pytest.fixture
def event(tmp_path):
    """A finished Agent call: a parent transcript plus the subagent's own."""
    parent = tmp_path / "parent.jsonl"
    parent.write_text(line("parent", input_tokens=999_999, output_tokens=999_999) + "\n")
    child = tmp_path / "parent" / "subagents" / "agent-abc123.jsonl"
    child.parent.mkdir(parents=True)
    first = line("m1", input_tokens=10, output_tokens=20, cache_read_input_tokens=30,
                 cache_creation_input_tokens=40, cache_creation={"ephemeral_1h_input_tokens": 15},
                 speed="standard")
    child.write_text("\n".join([
        json.dumps({"type": "user", "message": {"role": "user", "content": "hi"}}),
        first, first,  # one line per content block, same request
        "{broken", "[]", json.dumps({"message": None}),
        line("m2", model="<synthetic>", input_tokens=0, output_tokens=0),
        line("m3", input_tokens=1, output_tokens=2),
    ]) + "\n")
    return {
        "hook_event_name": "PostToolUse", "tool_name": "Agent", "tool_use_id": "toolu_1",
        "cwd": str(tmp_path), "tool_input": {"subagent_type": "worker", "prompt": "go"},
        "transcript_path": str(parent),
        "tool_response": {"status": "completed", "agentId": "abc123", "result": "All good"},
    }


def test_each_request_counts_once(event):
    first, second = usage_for_event(event)
    assert first == {
        "model": "claude-opus-5-6", "speed": "standard", "input_tokens": 10, "output_tokens": 20,
        "cache_read_tokens": 30, "cache_write_tokens": 40, "cache_write_1h_tokens": 15,
    }
    assert (second["input_tokens"], second["output_tokens"]) == (1, 2)


@pytest.mark.parametrize("response", [
    {"status": "completed"}, "plain text", {"agentId": "missing"}, {"agentId": "../../parent"},
    {"status": "async_launched", "agentId": "abc123"},
])
def test_parent_usage_is_never_charged_to_the_subagent(event, response):
    assert usage_for_event({**event, "tool_response": response}) == []


def test_explicit_agent_transcript_path_wins(event, tmp_path):
    other = tmp_path / "other.jsonl"
    other.write_text(line("x", input_tokens=7) + "\n")
    assert usage_for_event({**event, "agent_transcript_path": str(other)}) == read_requests(str(other))


def test_hook_script_posts_usage_the_api_accepts(event, tmp_path, client, board):
    """Run the real shell hook against a fake receiver, then replay it to the API."""
    received = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Receiver)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        subprocess.run(
            ["bash", str(HOOKS / "track_tools.sh")], input=json.dumps(event), text=True, timeout=30, check=True,
            env={**os.environ, "CLAUDE_CODE_SESSION_ID": "s1", "no_proxy": "127.0.0.1",
                 "AGENT_BOARD_API": f"http://127.0.0.1:{server.server_port}/api/v1",
                 "AGENT_BOARD_HOOK_LOG": str(tmp_path / "hook.log")},
        )
    finally:
        server.shutdown()
        server.server_close()

    [(path, body)] = received
    assert path == "/api/v1/tracking/sessions/s1/end"
    assert (body["status"], body["summary"], len(body["requests"])) == ("completed", "All good", 2)

    client.post("/api/v1/tracking/auto-register", json={"agent_name": "worker", "session_id": "s1"})
    result = client.post(path, json=body).json()
    # Opus 5.6: 11 input, 22 output, 30 cache read, 25 written for 5m and 15 for 1h
    assert result["cost_usd"] == pytest.approx((11 * 4 + 22 * 20 + 30 * 0.2 + 25 * 5 + 15 * 8) / 1e6)

#!/usr/bin/env python3
"""
track_agent.py — Track Claude Code Agent calls as Agent Board tickets.

Reads one hook event as JSON on stdin (run through track_agent.sh):

  PreToolUse    create a ticket and start it
  PostToolUse   close it with the agent's result. A background agent has only
                been launched at this point, so its ticket stays open.
  SubagentStop  close the ticket of a background agent

Event text is untrusted. It is only ever handled as data, and it is not logged.

Settings (environment variables):
  AGENT_BOARD_API           default http://localhost:8001/api/v1
  AGENT_BOARD_API_KEY       default: the "arjun" entry in tools/agent_keys.json
  AGENT_BOARD_HOOK_LOG      default /tmp/agent-board-hooks.log
  AGENT_BOARD_TICKET_STORE  default /tmp/agent-board-ticket-store.json
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode

API = os.environ.get("AGENT_BOARD_API", "http://localhost:8001/api/v1").rstrip("/")
LOG_FILE = os.environ.get("AGENT_BOARD_HOOK_LOG", "/tmp/agent-board-hooks.log")
TICKET_STORE = os.environ.get("AGENT_BOARD_TICKET_STORE", "/tmp/agent-board-ticket-store.json")
KEYS_FILE = Path(__file__).resolve().parent.parent / "tools" / "agent_keys.json"
KEY_NAME = "arjun"  # the orchestrator, which spawns the other agents
TIMEOUT_SECONDS = 3


def log(message: str) -> None:
    try:
        with open(LOG_FILE, "a") as f:
            f.write(f"[{datetime.now():%Y-%m-%dT%H:%M:%S}] track_agent: {message}\n")
    except OSError:
        pass


def text(value) -> str:
    """Return value if it is a string, without characters UTF-8 can't encode."""
    return value.encode("utf-8", "replace").decode() if isinstance(value, str) else ""


def as_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


# ─── API ───────────────────────────────────────────────────────────────────────


def api_key() -> str:
    key = os.environ.get("AGENT_BOARD_API_KEY")
    if key:
        return key
    with open(KEYS_FILE) as f:
        return json.load(f)[KEY_NAME]


def call(method: str, path: str, body: dict | None = None) -> dict:
    request = urllib.request.Request(
        API + path,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key()}"},
        method=method,
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        return json.load(response)


def find_project(name: str) -> int | None:
    for project in call("GET", "/projects/")["data"]:
        if name.lower() in (project["slug"].lower(), project["name"].lower()):
            return project["id"]
    return None


def find_or_create_project(name: str) -> int:
    project_id = find_project(name)
    if project_id is not None:
        return project_id
    title = name.replace("-", " ").replace("_", " ").title()
    try:
        return call("POST", "/projects/", {"name": title, "slug": name.lower()})["id"]
    except urllib.error.HTTPError as error:
        # 409: an agent started at the same moment may have just created it.
        project_id = find_project(name) if error.code == 409 else None
        if project_id is None:
            raise
        return project_id


# ─── Ticket store: which open ticket belongs to which call ─────────────────────


def update_store(change):
    """Run change(store) under a lock, because agents often start in parallel."""
    fd = os.open(TICKET_STORE, os.O_RDWR | os.O_CREAT, 0o600)
    with open(fd, "r+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            store = as_dict(json.load(f))
        except ValueError:
            store = {}
        result = change(store)
        f.seek(0)
        f.truncate()
        json.dump(store, f)
    return result


# ─── Reading events ────────────────────────────────────────────────────────────


def agent_name(tool_input: dict, prompt: str) -> str:
    name = text(tool_input.get("subagent_type")) or text(tool_input.get("agent_name"))
    if name:
        return name
    match = re.search(r"(?:you are|acting as|agent[:\s]+)\s*[`\"]?(\w+)", prompt, re.IGNORECASE)
    return match.group(1) if match else "subagent"


def project_name(cwd: str) -> str:
    """The folder after "projects" in cwd, or else the last folder."""
    parts = [part for part in cwd.split("/") if part]
    if "projects" in parts[:-1]:
        return parts[parts.index("projects") + 1]
    return parts[-1] if parts else "unknown"


def store_key(event: dict) -> str:
    """The same for the PreToolUse and PostToolUse events of one call."""
    tool_input = as_dict(event.get("tool_input"))
    prompt = text(tool_input.get("prompt"))
    return text(event.get("tool_use_id")) or f"{agent_name(tool_input, prompt)}:{prompt[:40]}"


def result_text(response) -> str:
    """The agent's answer, from any shape of tool_response."""
    if isinstance(response, dict):
        response = response.get("content") or response.get("result") or response.get("error")
    if isinstance(response, list):
        response = "\n".join(text(as_dict(block).get("text")) for block in response)
    return text(response).strip()


def track_tools_creates_tickets() -> bool:
    """True if track_tools.sh also runs for Agent calls.

    It registers a ticket itself, so creating one here would file the task twice.
    """
    config_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    files = [config_dir / "settings.json"]
    if os.environ.get("CLAUDE_PROJECT_DIR"):
        project = Path(os.environ["CLAUDE_PROJECT_DIR"]) / ".claude"
        files += [project / "settings.json", project / "settings.local.json"]
    for path in files:
        try:
            for entry in json.loads(path.read_text())["hooks"]["PreToolUse"]:
                matcher = entry.get("matcher") or "*"
                if matcher != "*" and not re.fullmatch(matcher, "Agent"):
                    continue
                if any("track_tools.sh" in hook.get("command", "") for hook in entry["hooks"]):
                    return True
        except (OSError, ValueError, KeyError, TypeError, AttributeError, re.error):
            continue  # missing, or not a shape we know
    return False


# ─── Handlers ──────────────────────────────────────────────────────────────────


def on_start(event: dict) -> None:
    if track_tools_creates_tickets():
        log("track_tools.sh already creates tickets for agents — skipping")
        return

    tool_input = as_dict(event.get("tool_input"))
    prompt = text(tool_input.get("prompt")) or text(tool_input.get("description"))
    name = agent_name(tool_input, prompt)
    project = project_name(text(event.get("cwd")))
    first_line = next((line.strip() for line in prompt.splitlines() if line.strip()), "Agent task")

    ticket = call("POST", "/tickets/", {
        "title": f"[{name}] {first_line[:80]}",
        "description": (
            "Auto-created by Claude Code hook.\n\n"
            f"**Agent**: {name}\n**Project**: {project}\n\n**Prompt**:\n{prompt[:500]}"
        ),
        "project_id": find_or_create_project(project),
        "priority": "p2",
        "tags": json.dumps(["auto-tracked", f"agent:{name}"]),  # the API takes a JSON string
    })
    # Store before starting, so the ticket can still be closed if /start fails.
    update_store(lambda store: store.update({store_key(event): ticket["id"]}))
    call("POST", f"/tickets/{ticket['id']}/start")
    log(f"created ticket {ticket['id']}")


def close(key: str, summary: str) -> None:
    ticket_id = update_store(lambda store: store.get(key))
    if ticket_id is None:
        return
    query = urlencode({"close_summary": summary[:300] or "Agent finished."})
    call("POST", f"/tickets/{int(ticket_id)}/done?{query}")
    # Forget it only once it is closed.
    update_store(lambda store: store.pop(key, None))
    log(f"closed ticket {ticket_id}")


def on_finish(event: dict) -> None:
    key = store_key(event)
    response = event.get("tool_response")
    if as_dict(response).get("status") != "async_launched":
        close(key, result_text(response))
        return

    # SubagentStop doesn't carry the tool_use_id, so file the ticket under the
    # agent's own ID from here on.
    agent_id = text(response.get("agentId"))

    def rekey(store: dict) -> None:
        if agent_id and key in store:
            store[f"agent:{agent_id}"] = store.pop(key)

    update_store(rekey)


def on_subagent_stop(event: dict) -> None:
    # A foreground agent isn't stored under its agent ID; PostToolUse closes it.
    close(f"agent:{text(event.get('agent_id'))}", text(event.get("last_assistant_message")).strip())


def main() -> None:
    event = as_dict(json.loads(sys.stdin.buffer.read()))
    kind = event.get("hook_event_name")
    if kind == "SubagentStop":
        on_subagent_stop(event)
    elif event.get("tool_name") == "Agent":
        if kind == "PreToolUse":
            on_start(event)
        elif kind == "PostToolUse":
            on_finish(event)


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as error:
        # Name the endpoint, not the body or query: those repeat the event text.
        log(f"ERROR: {error.code} from {error.url.partition('?')[0]}")
    except Exception as error:  # a tracking failure must never reach Claude Code
        reason = f": {error.reason}" if isinstance(error, urllib.error.URLError) else ""
        log(f"ERROR: {type(error).__name__}{reason}")

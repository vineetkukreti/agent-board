#!/usr/bin/env python3
"""
hook_key.py — The API key shared by the hooks, flush daemon, watcher and sprint ingest.

The key is never stored in this repository. It is looked up in this order:
    1. AGENT_BOARD_HOOK_KEY environment variable
    2. The file named by AGENT_BOARD_HOOK_KEY_FILE
       (default: ~/.config/agent-board/hook_key)

hooks/track_tools.sh does the same lookup in bash; keep the two in step.

Usage (the backend must be running):
    python3 tools/hook_key.py            # issue a key, replacing any previous one
    python3 tools/hook_key.py --check    # is a key configured? (never prints it)
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
import tempfile
from pathlib import Path

AGENT_NAME = "claude-code-hooks"
MISSING_KEY_HELP = "No hook API key configured. Start the backend, then run: python3 tools/hook_key.py"


def key_file() -> Path:
    override = os.environ.get("AGENT_BOARD_HOOK_KEY_FILE")
    if override:
        return Path(override)
    config = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(config) / "agent-board" / "hook_key"


def load_hook_key() -> str | None:
    """Return the configured key, or None. Read on every call so a new key needs no restart."""
    key = os.environ.get("AGENT_BOARD_HOOK_KEY", "").strip()
    if key:
        return key
    try:
        return key_file().read_text().strip() or None
    except OSError:
        return None


def save_hook_key(key: str) -> Path:
    """Write the key so that only the current user can ever read it."""
    path = key_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".hook_key-")  # created 0600
    try:
        with os.fdopen(fd, "w") as f:
            f.write(key + "\n")
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise
    return path


def _find_agent(base_url: str, name: str) -> int | None:
    from seed_agents import _get

    page = 1
    while True:
        status, body = _get(f"{base_url}/api/v1/agents/?page={page}&per_page=200")
        if status != 200:
            raise SystemExit(f"Could not list agents ({status}): {body.get('detail', body)}")
        for agent in body["data"]:
            if agent["name"] == name:
                return agent["id"]
        if page >= body["pagination"]["pages"]:
            return None
        page += 1


def issue_key(base_url: str, username: str, password: str) -> str:
    """Give the hooks' agent a new key, creating the agent the first time."""
    from seed_agents import _post, admin_login

    token = admin_login(base_url, username, password)
    agent_id = _find_agent(base_url, AGENT_NAME)
    if agent_id is None:
        status, body = _post(
            f"{base_url}/api/v1/agents/register",
            {"name": AGENT_NAME, "display_name": "Claude Code Hooks"},
            token,
        )
    else:
        status, body = _post(f"{base_url}/api/v1/agents/{agent_id}/rotate-key", {}, token)
    if status not in (200, 201):
        raise SystemExit(f"Could not issue a key ({status}): {body.get('detail', body)}")
    return body["api_key"]


def main() -> None:
    parser = argparse.ArgumentParser(description="Issue the API key used by the Agent Board hooks.")
    parser.add_argument("--board-url", default="http://localhost:8001")
    parser.add_argument("--admin-user", default=os.environ.get("BOARD_ADMIN_USER", "admin"))
    parser.add_argument("--check", action="store_true", help="Only report whether a key is configured")
    args = parser.parse_args()

    if args.check:
        if load_hook_key() is None:
            sys.exit(MISSING_KEY_HELP)
        print("Hook API key is configured.")
        return

    password = os.environ.get("BOARD_ADMIN_PASS") or getpass.getpass(f"Password for {args.admin_user}: ")
    path = save_hook_key(issue_key(args.board_url.rstrip("/"), args.admin_user, password))
    print(f"New hook API key saved to {path}. The previous key no longer works.")
    if os.environ.get("AGENT_BOARD_HOOK_KEY"):
        print("Warning: AGENT_BOARD_HOOK_KEY is set and overrides this file. Unset or update it.")


if __name__ == "__main__":
    main()

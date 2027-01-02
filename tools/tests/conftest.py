"""Run the CLI and SDK against a real backend with a throwaway database."""

from __future__ import annotations

import hashlib
import os
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

API_KEY = "test-agent-key"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(autouse=True)
def _no_ambient_key(monkeypatch):
    monkeypatch.delenv("AGENT_BOARD_API_KEY", raising=False)


@pytest.fixture(scope="session")
def server(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("board")
    db_path, log_path = tmp / "board.db", tmp / "server.log"
    url = f"http://127.0.0.1:{_free_port()}"
    with log_path.open("w") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", url.rsplit(":", 1)[1]],
            cwd=ROOT / "backend", env={**os.environ, "DB_PATH": str(db_path)}, stdout=log, stderr=log,
        )
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                urllib.request.urlopen(f"{url}/api/health", timeout=1).close()
                break
            except OSError:
                if proc.poll() is not None or time.monotonic() > deadline:
                    pytest.fail(f"Backend did not start:\n{log_path.read_text()}")
                time.sleep(0.1)
        yield SimpleNamespace(url=url, db_path=db_path)
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@pytest.fixture
def board(server):
    """An emptied board with one agent ('tester') and one project ('demo')."""
    conn = sqlite3.connect(server.db_path, isolation_level=None, timeout=10)
    conn.row_factory = sqlite3.Row
    for table in ("activity_log", "comments", "blockers", "standup_entries", "agent_sessions",
                  "tickets", "sprints", "projects", "agents"):
        conn.execute(f"DELETE FROM {table}")

    def insert(table, **row):
        return conn.execute(
            f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values())
        ).lastrowid

    def rows(sql, *params):
        return [dict(r) for r in conn.execute(sql, params)]

    agent_id = insert("agents", name="tester", display_name="Tester",
                      api_key_hash=hashlib.sha256(API_KEY.encode()).hexdigest())
    project_id = insert("projects", name="Demo Project", slug="demo")
    yield SimpleNamespace(url=server.url, insert=insert, rows=rows, agent_id=agent_id, project_id=project_id)
    conn.close()


@pytest.fixture
def cli(board):
    """Run agent_cli.py as a user would. Pass url= to point it elsewhere."""

    def run(*args, url=board.url, key=API_KEY):
        env = {**os.environ, "AGENT_BOARD_API_KEY": key}
        return subprocess.run(
            [sys.executable, str(ROOT / "tools" / "agent_cli.py"), "--url", url, *map(str, args)],
            capture_output=True, text=True, env=env, timeout=60,
        )

    return run


@pytest.fixture
def dead_url():
    """A local URL where nothing is listening."""
    return f"http://127.0.0.1:{_free_port()}"

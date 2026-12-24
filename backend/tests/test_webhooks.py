"""Outgoing webhooks, tested end to end against a real local HTTP receiver."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from app import database
from app.main import app
from app.services import webhook_service
from app.services.activity_service import log_activity

HOOKS = "/api/v1/hooks"
TICKETS = "/api/v1/tickets"
TRACKING = "/api/v1/tracking"


class Receiver:
    """Records requests and answers with the scripted statuses, then 200."""

    def __init__(self):
        self.requests: list[dict] = []
        self.statuses: list[int] = []
        self.always: int | None = None
        self.release = threading.Event()
        self.release.set()
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def _handle(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                receiver.requests.append({
                    "method": self.command, "path": self.path,
                    "headers": self.headers, "raw": raw,
                    "body": json.loads(raw) if raw else None,
                })
                receiver.release.wait(10)
                status = receiver.always or (receiver.statuses.pop(0) if receiver.statuses else 200)
                self.send_response(status)
                if 300 <= status < 400:
                    self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_POST = do_GET = _handle

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/hook"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def events(self):
        return [r["body"]["event"] for r in self.requests]

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture(autouse=True)
def fast_worker(monkeypatch):
    monkeypatch.setattr(webhook_service, "POLL_SECONDS", 0.02)


@pytest.fixture
def instant_retries(monkeypatch):
    monkeypatch.setattr(webhook_service, "RETRY_DELAYS_SECONDS", [0, 0, 0])


@pytest.fixture
def make_receiver():
    receivers = []

    def make():
        receivers.append(Receiver())
        return receivers[-1]

    yield make
    for r in receivers:
        r.close()


@pytest.fixture
def receiver(make_receiver):
    return make_receiver()


def wait_for(condition, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := condition():
            return result
        time.sleep(0.01)
    pytest.fail("condition not met in time")


def subscribe(client, url, events=("*",), **extra):
    response = client.post(f"{HOOKS}/", json={"url": url, "events": list(events), **extra})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def deliveries(client, webhook_id):
    return client.get(f"{HOOKS}/{webhook_id}/deliveries").json()


def create_ticket(client, board, title="Fix login"):
    response = client.post(f"{TICKETS}/", json={"title": title, "project_id": board.project_id})
    assert response.status_code == 201, response.text
    return response.json()["id"]


# --- Delivery ---------------------------------------------------------------


def test_creating_a_ticket_delivers_a_signed_event(client, board, receiver):
    webhook_id = subscribe(client, receiver.url, secret="s3cret")
    ticket_id = create_ticket(client, board)

    log = wait_for(lambda: deliveries(client, webhook_id)["data"])
    [request] = receiver.requests
    body = request["body"]
    assert body["event"] == request["headers"]["X-AgentBoard-Event"] == "ticket.created"
    assert body["id"] == request["headers"]["X-AgentBoard-Event-Id"] == log[0]["event_id"]
    assert body["payload"]["entity_id"] == ticket_id
    assert body["payload"]["project_id"] == board.project_id
    expected = hmac.new(b"s3cret", request["raw"], hashlib.sha256).hexdigest()
    assert request["headers"]["X-AgentBoard-Signature"] == f"sha256={expected}"
    assert (log[0]["success"], log[0]["status_code"], log[0]["attempt"]) == (1, 200, 1)
    assert board.rows("SELECT * FROM webhook_outbox") == []


def test_retries_until_the_receiver_recovers(client, board, receiver, instant_retries):
    receiver.statuses = [500, 503]
    webhook_id = subscribe(client, receiver.url)
    create_ticket(client, board)

    log = wait_for(lambda: len(d := deliveries(client, webhook_id)["data"]) == 3 and d)
    assert [(d["attempt"], d["status_code"], d["success"]) for d in reversed(log)] == [
        (1, 500, 0), (2, 503, 0), (3, 200, 1),
    ]
    assert len({r["body"]["id"] for r in receiver.requests}) == 1  # receivers can deduplicate
    assert board.rows("SELECT * FROM webhook_outbox") == []


def test_failed_attempt_waits_before_retrying(client, board, receiver):
    receiver.always = 500
    webhook_id = subscribe(client, receiver.url)
    create_ticket(client, board)

    wait_for(lambda: deliveries(client, webhook_id)["data"])
    [row] = board.rows(
        "SELECT status, attempt, strftime('%s', next_attempt_at) - strftime('%s', 'now') AS wait "
        "FROM webhook_outbox"
    )
    assert (row["status"], row["attempt"]) == ("pending", 1)
    assert 25 <= row["wait"] <= 30


def test_gives_up_after_the_last_attempt_and_can_be_requeued(
    client, board, receiver, instant_retries
):
    receiver.always = 500
    webhook_id = subscribe(client, receiver.url)
    create_ticket(client, board)

    wait_for(lambda: deliveries(client, webhook_id)["queue"]["failed"] == 1)
    assert len(receiver.requests) == 4  # first attempt + 3 retries

    receiver.always = None
    assert client.post(f"{HOOKS}/{webhook_id}/retry").json() == {"requeued": 1}
    wait_for(lambda: deliveries(client, webhook_id)["data"][0]["success"])
    assert deliveries(client, webhook_id)["queue"] == {"pending": 0, "failed": 0}
    assert client.post(f"{HOOKS}/999/retry").status_code == 404


def test_redirect_is_a_failure_not_a_silent_loss(client, board, receiver):
    receiver.statuses = [302]
    webhook_id = subscribe(client, receiver.url)
    create_ticket(client, board)

    [entry] = wait_for(lambda: deliveries(client, webhook_id)["data"])
    assert (entry["success"], entry["status_code"]) == (0, 302)
    assert [r["path"] for r in receiver.requests] == ["/hook"]


def test_slow_receiver_blocks_neither_the_api_nor_other_webhooks(client, board, make_receiver):
    slow, fast = make_receiver(), make_receiver()
    slow.release.clear()
    slow_id = subscribe(client, slow.url)
    subscribe(client, fast.url)

    create_ticket(client, board, "first")
    wait_for(lambda: slow.requests)
    create_ticket(client, board, "second")  # the API still answers
    wait_for(lambda: len(fast.requests) == 2)
    assert len(slow.requests) == 1
    assert deliveries(client, slow_id)["data"] == []

    slow.release.set()
    wait_for(lambda: len(slow.requests) == 2)
    assert [r["body"]["payload"]["new_value"] for r in slow.requests] == ["first", "second"]


# --- Durability -------------------------------------------------------------


def test_event_survives_a_restart(db_path, make_receiver):
    """Queue while the worker is stopped, then start the server."""
    receiver = make_receiver()

    async def queue_events():
        await database.init_db()
        async with database.get_db_ctx() as db:
            await db.execute("INSERT INTO webhooks (url) VALUES (?)", (receiver.url,))
            await log_activity(db, "ticket.done", "ticket", 1, None, None, None, "done", "kept")
            await db.commit()
            # A change that is rolled back must not produce an event.
            await log_activity(db, "ticket.done", "ticket", 2, None, None, None, "done", "lost")
            await db.rollback()

    asyncio.run(queue_events())
    assert receiver.requests == []

    with TestClient(app):
        wait_for(lambda: receiver.requests)
        time.sleep(0.1)
    assert [r["body"]["payload"]["summary"] for r in receiver.requests] == ["kept"]


def test_claimed_event_is_hidden_then_repeated_after_a_crash(db_path):
    async def scenario():
        await database.init_db()
        async with database.get_db_ctx() as db:
            await db.execute("INSERT INTO webhooks (url) VALUES ('http://localhost/x')")
            await webhook_service.enqueue_event(db, "ticket.done", {})
            await db.commit()

        first = await webhook_service._claim_next(1)
        assert await webhook_service._claim_next(1) is None  # another worker gets nothing

        async with database.get_db_ctx() as db:  # the claim runs out
            await db.execute("UPDATE webhook_outbox SET next_attempt_at = datetime('now', '-1 second')")
            await db.commit()
        second = await webhook_service._claim_next(1)
        assert (first["event_id"], first["attempt"]) == (second["event_id"], 1)
        assert second["attempt"] == 2

    asyncio.run(scenario())


def test_existing_database_gains_the_event_id_column(db_path):
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE webhooks (id INTEGER PRIMARY KEY, url TEXT NOT NULL, secret TEXT,
                events TEXT NOT NULL DEFAULT '["*"]', is_active INTEGER NOT NULL DEFAULT 1);
            CREATE TABLE webhook_deliveries (id INTEGER PRIMARY KEY, webhook_id INTEGER NOT NULL,
                event TEXT NOT NULL, payload TEXT NOT NULL);
            INSERT INTO webhook_deliveries (webhook_id, event, payload) VALUES (1, 'old', '{}');
            """
        )
    asyncio.run(database.init_db())
    asyncio.run(database.init_db())  # safe to run on every start
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT event, event_id FROM webhook_deliveries").fetchall() == [("old", None)]


# --- Which events are sent --------------------------------------------------


@pytest.mark.parametrize("patterns, event, expected", [
    (["*"], "ticket.done", True),
    (["ticket.done"], "ticket.done", True),
    (["ticket.*"], "ticket.done", True),
    (["ticket.*"], "tickets.done", False),
    (["sprint.*", "agent.created"], "ticket.done", False),
    ([], "ticket.done", False),
])
def test_is_subscribed(patterns, event, expected):
    assert webhook_service.is_subscribed(patterns, event) is expected


def test_only_active_subscribed_webhooks_receive_events(client, board, make_receiver):
    matching, other, paused = make_receiver(), make_receiver(), make_receiver()
    subscribe(client, matching.url, ["ticket.*"])
    subscribe(client, other.url, ["sprint.*"])
    paused_id = subscribe(client, paused.url)
    client.put(f"{HOOKS}/{paused_id}", json={"is_active": False})

    create_ticket(client, board)
    wait_for(lambda: matching.requests)
    assert board.rows("SELECT * FROM webhook_outbox WHERE webhook_id != 1") == []
    assert other.requests == paused.requests == []


def test_malformed_subscription_does_not_break_ticket_writes(client, board):
    board.conn.execute(
        "INSERT INTO webhooks (url, events) VALUES ('http://127.0.0.1:9/x', 'not json')"
    )
    create_ticket(client, board)


def test_bulk_changes_send_one_event_per_changed_ticket(client, board, receiver):
    subscribe(client, receiver.url)
    todo, started = board.add_ticket("todo"), board.add_ticket("in_progress")

    client.post(f"{TICKETS}/bulk/status", json={"ticket_ids": [todo, started], "status": "in_progress"})
    client.post(f"{TICKETS}/bulk/assign", json={"ticket_ids": [todo, started], "assignee_id": board.agent_id})

    wait_for(lambda: len(receiver.requests) == 3)
    sent = [(r["body"]["event"], r["body"]["payload"]["entity_id"]) for r in receiver.requests]
    assert sent == [("ticket.in_progress", todo), ("ticket.updated", todo), ("ticket.updated", started)]


def test_agent_session_sends_its_whole_lifecycle(client, board, receiver, tmp_path):
    subscribe(client, receiver.url)
    started = client.post(f"{TRACKING}/auto-register", json={
        "agent_name": "new-agent", "task_title": "Do work", "task_description": "Do work",
        "cwd": str(tmp_path / "demo"), "session_id": "s1",
    })
    assert started.status_code == 201, started.text
    ended = client.post(f"{TRACKING}/sessions/s1/end", json={"status": "completed"})
    assert ended.status_code == 200, ended.text

    wait_for(lambda: len(receiver.requests) == 7)
    assert receiver.events == [
        "agent.created", "project.created", "ticket.created", "session.started",
        "ticket.done", "sprint.completed", "session.ended",
    ]
    assert receiver.requests[-1]["body"]["payload"]["ticket_id"] == started.json()["ticket_id"]


# --- Management API ---------------------------------------------------------


@pytest.mark.parametrize("url", ["file:///etc/hostname", "ftp://host/x", "localhost:9000", "http://", ""])
def test_rejects_urls_that_are_not_http(client, board, url):
    webhook_id = subscribe(client, "http://127.0.0.1:9/x")
    assert client.post(f"{HOOKS}/", json={"url": url}).status_code == 422
    assert client.post(f"{HOOKS}/test", json={"url": url}).status_code == 422
    assert client.put(f"{HOOKS}/{webhook_id}", json={"url": url}).status_code == 422


def test_file_url_saved_before_validation_is_never_opened():
    result = webhook_service._post_blocking("file:///etc/hostname", None, "id", "test", "{}")
    assert result == (False, 0, "URL must be http or https")


def test_test_endpoint_signs_and_reports_the_result(client, board, receiver):
    receiver.statuses = [200, 500]
    body = {"url": receiver.url, "secret": "s3cret"}
    assert client.post(f"{HOOKS}/test", json=body).json() == {"success": True, "status_code": 200}
    failed = client.post(f"{HOOKS}/test", json=body).json()
    assert (failed["success"], failed["status_code"]) == (False, 500)
    assert receiver.requests[0]["headers"]["X-AgentBoard-Signature"].startswith("sha256=")
    assert board.rows("SELECT * FROM webhook_deliveries") == []


def test_deleting_a_webhook_drops_its_queue(client, board, receiver):
    receiver.always = 500
    webhook_id = subscribe(client, receiver.url)
    create_ticket(client, board)
    wait_for(lambda: deliveries(client, webhook_id)["data"])
    assert client.delete(f"{HOOKS}/{webhook_id}").status_code == 204
    assert board.rows("SELECT * FROM webhook_outbox") == []

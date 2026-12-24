"""
Agent Board — Outgoing webhooks, delivered through a transactional outbox.

enqueue_event() writes one webhook_outbox row per subscribed webhook inside the
caller's transaction, so an event exists if and only if the change it describes
was committed. run_worker() sends the rows in the background and retries
failures, so a slow or broken receiver never delays an API request.

Delivery is at least once: if the server stops between sending a request and
recording the result, the event is sent again with the same id.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from typing import NamedTuple, Optional
from urllib.parse import urlsplit

import aiosqlite

from app.database import get_db_ctx

logger = logging.getLogger("agent_board.webhooks")

POLL_SECONDS = 2.0
REQUEST_TIMEOUT_SECONDS = 10
# Wait after each failed attempt; when the list runs out the event is 'failed'.
RETRY_DELAYS_SECONDS = [30, 120, 480, 1920, 7680]
# How long a claimed event stays hidden before a crashed attempt is repeated.
# Must be longer than one request can take.
CLAIM_SECONDS = 60


class PostResult(NamedTuple):
    success: bool
    status_code: int  # 0 when no HTTP response was received
    body: str


# ---------------------------------------------------------------------------
# Producing events
# ---------------------------------------------------------------------------


def is_subscribed(patterns: list[str], event: str) -> bool:
    """True if any pattern matches: '*', an exact name, or a 'ticket.*' prefix."""
    return any(
        p == "*" or p == event or (p.endswith(".*") and event.startswith(p[:-1]))
        for p in patterns
    )


def _parse_patterns(raw: str) -> list[str]:
    """Read webhooks.events. This runs inside ticket writes, so it never raises."""
    try:
        return [p for p in json.loads(raw) if isinstance(p, str)]
    except (ValueError, TypeError):
        return ["*"]


def build_body(event_id: str, event: str, payload: dict) -> str:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    return json.dumps({"id": event_id, "event": event, "timestamp": now, "payload": payload})


async def enqueue_event(db: aiosqlite.Connection, event: str, payload: dict) -> None:
    """Queue *event* for every active webhook subscribed to it.

    Does NOT commit: call it before committing the change it describes.
    log_activity() already calls this, so routes only need it for events that
    do not belong in the activity feed.
    """
    cursor = await db.execute("SELECT id, events FROM webhooks WHERE is_active = 1")
    webhook_ids = [
        row["id"] for row in await cursor.fetchall()
        if is_subscribed(_parse_patterns(row["events"]), event)
    ]
    if not webhook_ids:
        return

    event_id = str(uuid.uuid4())
    body = build_body(event_id, event, payload)
    await db.executemany(
        "INSERT INTO webhook_outbox (webhook_id, event_id, event, body) VALUES (?, ?, ?, ?)",
        [(webhook_id, event_id, event, body) for webhook_id in webhook_ids],
    )


# ---------------------------------------------------------------------------
# Sending one request
# ---------------------------------------------------------------------------


def is_http_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return parts.scheme in ("http", "https") and bool(parts.hostname)
    except ValueError:
        return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Report a redirect as a failure.

    urllib would follow it with a GET and drop the body, so the event would be
    lost while the delivery looked successful.
    """

    def redirect_request(self, *args, **kwargs):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _post_blocking(
    url: str, secret: Optional[str], event_id: str, event: str, body: str
) -> PostResult:
    # urllib also opens file:// and ftp:// URLs.
    if not is_http_url(url):
        return PostResult(False, 0, "URL must be http or https")

    data = body.encode()
    headers = {
        "Content-Type": "application/json",
        "X-AgentBoard-Event": event,
        "X-AgentBoard-Event-Id": event_id,
    }
    if secret:
        digest = hmac.new(secret.encode(), data, hashlib.sha256).hexdigest()
        headers["X-AgentBoard-Signature"] = f"sha256={digest}"

    try:
        request = urllib.request.Request(url, data=data, headers=headers, method="POST")
        with _opener.open(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            # The status decides the outcome; the opener raises for non-2xx.
            status_code = response.status
            try:
                text = response.read(500).decode(errors="replace")
            except Exception as exc:
                text = f"(could not read response: {exc})"
            return PostResult(True, status_code, text)
    except urllib.error.HTTPError as exc:
        with exc:
            return PostResult(False, exc.code, exc.reason or "")
    except Exception as exc:
        return PostResult(False, 0, str(exc)[:500])


async def post(
    url: str, secret: Optional[str], event_id: str, event: str, body: str
) -> PostResult:
    """Send one webhook request without blocking the event loop. Never raises."""
    return await asyncio.to_thread(_post_blocking, url, secret, event_id, event, body)


# ---------------------------------------------------------------------------
# Background worker
# ---------------------------------------------------------------------------


async def _due_webhook_ids() -> list[int]:
    async with get_db_ctx() as db:
        cursor = await db.execute(
            """
            SELECT DISTINCT o.webhook_id
            FROM webhook_outbox o JOIN webhooks w ON w.id = o.webhook_id
            WHERE o.status = 'pending' AND o.next_attempt_at <= datetime('now')
              AND w.is_active = 1
            """
        )
        return [row["webhook_id"] for row in await cursor.fetchall()]


async def _claim_next(webhook_id: int) -> Optional[dict]:
    """Take the oldest due event and hide it from other workers for a while.

    Committed before sending, so no database lock is held during the request.
    """
    async with get_db_ctx() as db:
        cursor = await db.execute(
            """
            UPDATE webhook_outbox
            SET attempt = attempt + 1, next_attempt_at = datetime('now', ?)
            WHERE id = (
                SELECT o.id
                FROM webhook_outbox o JOIN webhooks w ON w.id = o.webhook_id
                WHERE o.webhook_id = ? AND o.status = 'pending'
                  AND o.next_attempt_at <= datetime('now') AND w.is_active = 1
                ORDER BY o.id LIMIT 1
            )
            RETURNING id, webhook_id, event_id, event, body, attempt
            """,
            (f"+{CLAIM_SECONDS} seconds", webhook_id),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        cursor = await db.execute(
            "SELECT url, secret FROM webhooks WHERE id = ?", (webhook_id,)
        )
        job = {**dict(row), **dict(await cursor.fetchone())}
        await db.commit()
        return job


async def _record_result(job: dict, result: PostResult) -> None:
    async with get_db_ctx() as db:
        # Selecting from webhooks makes this a no-op if the webhook was deleted
        # while the request was in flight.
        await db.execute(
            """
            INSERT INTO webhook_deliveries
                (webhook_id, event_id, event, payload, status_code, response_body, success, attempt)
            SELECT id, ?, ?, ?, ?, ?, ?, ? FROM webhooks WHERE id = ?
            """,
            (job["event_id"], job["event"], job["body"][:2000], result.status_code,
             result.body, int(result.success), job["attempt"], job["webhook_id"]),
        )
        if result.success:
            await db.execute("DELETE FROM webhook_outbox WHERE id = ?", (job["id"],))
        elif job["attempt"] > len(RETRY_DELAYS_SECONDS):
            await db.execute(
                "UPDATE webhook_outbox SET status = 'failed' WHERE id = ?", (job["id"],)
            )
        else:
            delay = RETRY_DELAYS_SECONDS[job["attempt"] - 1]
            await db.execute(
                "UPDATE webhook_outbox SET next_attempt_at = datetime('now', ?) WHERE id = ?",
                (f"+{delay} seconds", job["id"]),
            )
        await db.commit()


async def _drain(webhook_id: int) -> None:
    """Send one webhook's due events in order, pausing at the first failure."""
    try:
        while job := await _claim_next(webhook_id):
            result = await post(
                job["url"], job["secret"], job["event_id"], job["event"], job["body"]
            )
            await _record_result(job, result)
            if not result.success:
                logger.warning(
                    "Webhook %s: attempt %s of %s failed (status %s)",
                    webhook_id, job["attempt"], job["event"], result.status_code,
                )
                return
    except Exception:
        logger.exception("Webhook %s: delivery error, will retry", webhook_id)


async def run_worker() -> None:
    """Deliver queued events until cancelled.

    Each webhook gets its own task, so a slow receiver only delays itself.
    """
    tasks: dict[int, asyncio.Task] = {}
    try:
        while True:
            try:
                for webhook_id in await _due_webhook_ids():
                    if webhook_id not in tasks or tasks[webhook_id].done():
                        tasks[webhook_id] = asyncio.create_task(_drain(webhook_id))
            except Exception:
                logger.exception("Webhook worker could not read the outbox, will retry")
            await asyncio.sleep(POLL_SECONDS)
    finally:
        for task in tasks.values():
            task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)

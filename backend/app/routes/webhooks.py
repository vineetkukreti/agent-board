"""
Webhook management API — CRUD for webhook subscriptions + delivery history.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Annotated, Optional

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import AfterValidator, BaseModel

from app.database import get_db
from app.middleware.auth import require_auth
from app.services.webhook_service import build_body, is_http_url, post

router = APIRouter()


def _check_url(url: str) -> str:
    if not is_http_url(url):
        raise ValueError("url must be an http or https URL")
    return url


WebhookUrl = Annotated[str, AfterValidator(_check_url)]


class WebhookCreate(BaseModel):
    url: WebhookUrl
    secret: Optional[str] = None
    events: list[str] = ["*"]
    description: Optional[str] = None


class WebhookUpdate(BaseModel):
    url: Optional[WebhookUrl] = None
    secret: Optional[str] = None
    events: Optional[list[str]] = None
    is_active: Optional[bool] = None
    description: Optional[str] = None


@router.get("/")
async def list_webhooks(
    db: aiosqlite.Connection = Depends(get_db),
    _current=Depends(require_auth),
):
    cursor = await db.execute(
        "SELECT id, url, events, is_active, description, created_at, updated_at FROM webhooks ORDER BY created_at DESC"
    )
    rows = await cursor.fetchall()
    return {"data": [dict(r) for r in rows]}


@router.post("/", status_code=status.HTTP_201_CREATED)
async def create_webhook(
    body: WebhookCreate,
    db: aiosqlite.Connection = Depends(get_db),
    _current=Depends(require_auth),
):
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    cursor = await db.execute(
        """INSERT INTO webhooks (url, secret, events, description, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (body.url, body.secret, json.dumps(body.events), body.description, now, now),
    )
    await db.commit()
    return {"id": cursor.lastrowid, "url": body.url, "events": body.events}


@router.put("/{webhook_id}")
async def update_webhook(
    webhook_id: int,
    body: WebhookUpdate,
    db: aiosqlite.Connection = Depends(get_db),
    _current=Depends(require_auth),
):
    cursor = await db.execute("SELECT id FROM webhooks WHERE id = ?", (webhook_id,))
    if await cursor.fetchone() is None:
        raise HTTPException(status_code=404, detail="Webhook not found")

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    updates = []
    params = []
    if body.url is not None:
        updates.append("url = ?")
        params.append(body.url)
    if body.secret is not None:
        updates.append("secret = ?")
        params.append(body.secret)
    if body.events is not None:
        updates.append("events = ?")
        params.append(json.dumps(body.events))
    if body.is_active is not None:
        updates.append("is_active = ?")
        params.append(1 if body.is_active else 0)
    if body.description is not None:
        updates.append("description = ?")
        params.append(body.description)

    if updates:
        updates.append("updated_at = ?")
        params.append(now)
        params.append(webhook_id)
        await db.execute(f"UPDATE webhooks SET {', '.join(updates)} WHERE id = ?", params)
        await db.commit()

    return {"ok": True}


@router.delete("/{webhook_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_webhook(
    webhook_id: int,
    db: aiosqlite.Connection = Depends(get_db),
    _current=Depends(require_auth),
):
    await db.execute("DELETE FROM webhooks WHERE id = ?", (webhook_id,))
    await db.commit()


@router.get("/{webhook_id}/deliveries")
async def list_deliveries(
    webhook_id: int,
    limit: int = 50,
    db: aiosqlite.Connection = Depends(get_db),
    _current=Depends(require_auth),
):
    cursor = await db.execute(
        """SELECT id, event_id, event, status_code, response_body, success, attempt, created_at
           FROM webhook_deliveries WHERE webhook_id = ?
           ORDER BY id DESC LIMIT ?""",
        (webhook_id, limit),
    )
    rows = await cursor.fetchall()

    cursor = await db.execute(
        "SELECT status, COUNT(*) AS n FROM webhook_outbox WHERE webhook_id = ? GROUP BY status",
        (webhook_id,),
    )
    queue = {"pending": 0, "failed": 0}
    queue.update({r["status"]: r["n"] for r in await cursor.fetchall()})
    return {"data": [dict(r) for r in rows], "queue": queue}


@router.post("/{webhook_id}/retry")
async def retry_failed(
    webhook_id: int,
    db: aiosqlite.Connection = Depends(get_db),
    _current=Depends(require_auth),
):
    """Requeue every event that ran out of attempts, with a fresh set of attempts."""
    cursor = await db.execute("SELECT id FROM webhooks WHERE id = ?", (webhook_id,))
    if await cursor.fetchone() is None:
        raise HTTPException(status_code=404, detail="Webhook not found")

    cursor = await db.execute(
        "UPDATE webhook_outbox SET status = 'pending', attempt = 0, next_attempt_at = datetime('now') "
        "WHERE webhook_id = ? AND status = 'failed'",
        (webhook_id,),
    )
    await db.commit()
    return {"requeued": cursor.rowcount}


@router.post("/test", status_code=status.HTTP_200_OK)
async def test_webhook(
    body: WebhookCreate,
    _current=Depends(require_auth),
):
    """Send a test event to a webhook URL without saving it."""
    event_id = str(uuid.uuid4())
    payload = {"message": "This is a test webhook from Agent Board"}
    result = await post(
        body.url, body.secret, event_id, "test", build_body(event_id, "test", payload)
    )
    response = {"success": result.success, "status_code": result.status_code}
    if not result.success:
        response["error"] = result.body[:200]
    return response

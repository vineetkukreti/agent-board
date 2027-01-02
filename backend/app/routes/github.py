"""
Agent Board — GitHub webhook integration.

POST /github  — receive GitHub webhook payloads (push, pull_request, check_run)

Validates optional webhook signature via GITHUB_WEBHOOK_SECRET env var.
Matches commit messages / PR titles / branch names to ticket IDs, see
app/services/github_refs.py. Each delivery is applied at most once.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
from typing import Optional

from fastapi import APIRouter, HTTPException, Request, status

from app.database import get_db_ctx
from app.services.activity_service import log_activity
from app.services.ci_blockers import FAILED, PASSED, has_failing_check, record_check
from app.services.github_refs import commit_ticket_ids, pull_request_ticket_ids, ticket_ids

router = APIRouter()
logger = logging.getLogger("agent_board.github")

# GitHub allows a redelivery for a few days, so a month is ample.
DELIVERY_RETENTION = "-30 days"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _verify_signature(payload: bytes, signature: str, secret: str) -> bool:
    """Verify GitHub webhook HMAC-SHA256 signature."""
    expected = "sha256=" + hmac.new(
        secret.encode(), payload, hashlib.sha256
    ).hexdigest()
    # Compare bytes: compare_digest raises on a str with non-ASCII characters.
    return hmac.compare_digest(expected.encode(), signature.encode())


async def _claim_delivery(db, delivery_id: str, event: str) -> bool:
    """Open the write transaction and record the delivery. False if seen before.

    The ID is committed together with the changes, so a delivery that fails
    halfway leaves nothing behind and can be sent again.
    """
    await db.execute("BEGIN IMMEDIATE")
    if not delivery_id:
        return True
    await db.execute(
        "DELETE FROM github_deliveries WHERE received_at < datetime('now', ?)",
        (DELIVERY_RETENTION,),
    )
    cursor = await db.execute(
        "INSERT OR IGNORE INTO github_deliveries (delivery_id, event) VALUES (?, ?)",
        (delivery_id, event),
    )
    return cursor.rowcount == 1


async def _get_ticket(db, ticket_id: int) -> Optional[dict]:
    """Fetch a ticket row by ID, return as dict or None."""
    cursor = await db.execute(
        "SELECT id, title, status, project_id, metadata FROM tickets WHERE id = ?",
        (ticket_id,),
    )
    row = await cursor.fetchone()
    return dict(row) if row else None


async def _add_comment(db, ticket_id: int, body: str, project_id: int) -> None:
    """Add a system comment to a ticket (author_id=NULL for webhook comments).

    Falls back gracefully if the comments table still has a NOT NULL
    constraint on author_id (older schema) — in that case we skip the
    comment insert and only log the activity.
    """
    try:
        await db.execute(
            """
            INSERT INTO comments (ticket_id, author_id, body, metadata)
            VALUES (?, NULL, ?, '{"source": "github_webhook"}')
            """,
            (ticket_id, body),
        )
    except Exception:
        # Older schema with NOT NULL author_id — log as activity only
        logger.debug(
            "Could not insert webhook comment (author_id NOT NULL constraint); "
            "logging as activity instead."
        )

    await log_activity(
        db,
        event_type="ticket.github_comment",
        entity_type="ticket",
        entity_id=ticket_id,
        agent_id=None,
        project_id=project_id,
        old_value=None,
        new_value=body,
        summary=f"GitHub webhook added comment to ticket #{ticket_id}",
    )


async def _update_ticket_metadata(db, ticket_id: int, updates: dict) -> None:
    """Merge updates into the ticket's metadata JSON field."""
    cursor = await db.execute(
        "SELECT metadata FROM tickets WHERE id = ?", (ticket_id,)
    )
    row = await cursor.fetchone()
    if not row:
        return

    try:
        existing = json.loads(row["metadata"] or "{}")
    except (json.JSONDecodeError, TypeError):
        existing = {}

    existing.update(updates)

    await db.execute(
        "UPDATE tickets SET metadata = ?, updated_at = datetime('now') WHERE id = ?",
        (json.dumps(existing), ticket_id),
    )


# ---------------------------------------------------------------------------
# Event handlers
# ---------------------------------------------------------------------------


async def _handle_push(payload: dict, delivery_id: str = "") -> dict:
    """Handle push event — match commits to tickets, add comments."""
    commits = payload.get("commits") or []
    repo_name = payload.get("repository", {}).get("full_name", "unknown")
    ref = payload.get("ref", "")
    branch = ref.replace("refs/heads/", "") if ref.startswith("refs/heads/") else ref

    matched_tickets: list[int] = []

    async with get_db_ctx() as db:
        if not await _claim_delivery(db, delivery_id, "push"):
            return {"event": "push", "duplicate": True, "tickets_matched": []}

        for commit in commits:
            message = commit.get("message") or ""
            author = (commit.get("author") or {}).get("name", "unknown")
            sha = commit.get("id", "")[:8]
            url = commit.get("url", "")

            # The branch name can carry the ticket as well
            for tid in sorted(commit_ticket_ids(commit) | ticket_ids(branch)):
                ticket = await _get_ticket(db, tid)
                if not ticket:
                    continue

                comment = (
                    f"**Commit** [`{sha}`]({url}) on `{repo_name}/{branch}`\n"
                    f"**Author:** {author}\n"
                    f"**Message:** {message}"
                )
                await _add_comment(db, tid, comment, ticket["project_id"])
                matched_tickets.append(tid)

        await db.commit()

    return {
        "event": "push",
        "commits_processed": len(commits),
        "tickets_matched": matched_tickets,
    }


async def _handle_pull_request(payload: dict, delivery_id: str = "") -> dict:
    """Handle pull_request event — link PRs to tickets, auto-close on merge."""
    action = payload.get("action", "")
    pr = payload.get("pull_request", {})
    pr_url = pr.get("html_url", "")
    pr_title = pr.get("title", "")
    pr_body = pr.get("body", "") or ""
    pr_number = pr.get("number", 0)
    pr_merged = pr.get("merged", False)
    branch = (pr.get("head") or {}).get("ref", "")
    repo_name = payload.get("repository", {}).get("full_name", "unknown")

    referenced, closing = pull_request_ticket_ids(pr_title, pr_body, branch)

    matched_tickets: list[int] = []

    async with get_db_ctx() as db:
        if not await _claim_delivery(db, delivery_id, "pull_request"):
            return {"event": "pull_request", "duplicate": True, "tickets_matched": []}

        for tid in sorted(referenced):
            ticket = await _get_ticket(db, tid)
            if not ticket:
                continue

            matched_tickets.append(tid)

            if action == "opened" or action == "reopened":
                # Link PR to ticket via metadata
                await _update_ticket_metadata(db, tid, {
                    "pr_url": pr_url,
                    "pr_number": pr_number,
                    "pr_status": "open",
                    "pr_repo": repo_name,
                })

                comment = (
                    f"**Pull Request Opened:** [#{pr_number} {pr_title}]({pr_url})\n"
                    f"**Branch:** `{branch}`\n"
                    f"**Repo:** {repo_name}"
                )
                await _add_comment(db, tid, comment, ticket["project_id"])

                await log_activity(
                    db,
                    event_type="ticket.pr_linked",
                    entity_type="ticket",
                    entity_id=tid,
                    agent_id=None,
                    project_id=ticket["project_id"],
                    old_value=None,
                    new_value=pr_url,
                    summary=f"PR #{pr_number} linked to ticket #{tid}",
                )

            elif action == "closed" and pr_merged and tid not in closing:
                await _update_ticket_metadata(db, tid, {
                    "pr_url": pr_url,
                    "pr_number": pr_number,
                    "pr_status": "merged",
                    "pr_repo": repo_name,
                })

                comment = (
                    f"**Pull Request Merged:** [#{pr_number} {pr_title}]({pr_url})\n"
                    f"Status unchanged: this ticket is only mentioned in the description."
                )
                await _add_comment(db, tid, comment, ticket["project_id"])

            elif action == "closed" and pr_merged:
                # Auto-move ticket to done
                await _update_ticket_metadata(db, tid, {
                    "pr_url": pr_url,
                    "pr_number": pr_number,
                    "pr_status": "merged",
                    "pr_repo": repo_name,
                })

                current_status = ticket["status"]
                if current_status not in ("done", "cancelled"):
                    await db.execute(
                        "UPDATE tickets SET status = 'done', closed_at = datetime('now'), "
                        "updated_at = datetime('now') WHERE id = ?",
                        (tid,),
                    )
                    await log_activity(
                        db,
                        event_type="ticket.done",
                        entity_type="ticket",
                        entity_id=tid,
                        agent_id=None,
                        project_id=ticket["project_id"],
                        old_value=current_status,
                        new_value="done",
                        summary=f"Ticket #{tid} auto-closed: PR #{pr_number} merged",
                    )

                comment = (
                    f"**Pull Request Merged:** [#{pr_number} {pr_title}]({pr_url})\n"
                    f"Ticket automatically moved to **done**."
                )
                await _add_comment(db, tid, comment, ticket["project_id"])

            elif action == "closed" and not pr_merged:
                # PR closed without merge
                await _update_ticket_metadata(db, tid, {
                    "pr_url": pr_url,
                    "pr_number": pr_number,
                    "pr_status": "closed",
                    "pr_repo": repo_name,
                })

                comment = (
                    f"**Pull Request Closed** (not merged): "
                    f"[#{pr_number} {pr_title}]({pr_url})"
                )
                await _add_comment(db, tid, comment, ticket["project_id"])

        await db.commit()

    return {
        "event": "pull_request",
        "action": action,
        "pr_number": pr_number,
        "tickets_matched": matched_tickets,
    }


async def _handle_check_run(payload: dict, delivery_id: str = "") -> dict:
    """Handle check_run event — add badge/blocker based on CI result."""
    action = payload.get("action", "")
    check_run = payload.get("check_run", {})
    conclusion = check_run.get("conclusion", "")
    name = check_run.get("name", "")
    html_url = check_run.get("html_url", "")
    repo_name = payload.get("repository", {}).get("full_name", "unknown")

    if action != "completed":
        return {"event": "check_run", "action": action, "skipped": True}

    if conclusion not in FAILED | PASSED:
        # Cancelled, skipped and neutral runs say nothing about the code.
        return {"event": "check_run", "conclusion": conclusion, "skipped": True}

    suite = check_run.get("check_suite") or {}
    head_sha = check_run.get("head_sha") or ""

    matched_tickets: list[int] = []

    async with get_db_ctx() as db:
        if not await _claim_delivery(db, delivery_id, "check_run"):
            return {"event": "check_run", "duplicate": True, "tickets_matched": []}

        for tid in sorted(ticket_ids(suite.get("head_branch"))):
            ticket = await _get_ticket(db, tid)
            if not ticket:
                continue

            matched_tickets.append(tid)
            outcome = await record_check(
                db,
                ticket_id=tid,
                repo=repo_name,
                name=name,
                suite_id=str(suite.get("id") or ""),
                head_sha=head_sha,
                started_at=check_run.get("started_at") or "",
                conclusion=conclusion,
                reason=f"CI check '{name}' failed — {html_url}",
            )
            if outcome.stale:
                continue

            passed = conclusion in PASSED
            # One green check must not hide another one that still fails.
            if not passed or not await has_failing_check(db, tid):
                await _update_ticket_metadata(db, tid, {
                    "ci_status": "success" if passed else "failure",
                    "ci_check_name": name,
                    "ci_url": html_url,
                })

            comment = (
                f"**CI {'Passed' if passed else 'Failed'}:** `{name}` on `{head_sha[:8]}`\n"
                f"[View check]({html_url})"
            )
            if outcome.opened:
                comment += "\nA blocker has been added to this ticket."
            elif outcome.resolved:
                comment += "\nThe blocker for this check has been resolved."
            await _add_comment(db, tid, comment, ticket["project_id"])

            if outcome.opened:
                await log_activity(
                    db,
                    event_type="ticket.blocker_added",
                    entity_type="ticket",
                    entity_id=tid,
                    agent_id=None,
                    project_id=ticket["project_id"],
                    old_value=None,
                    new_value=f"CI '{name}' failed",
                    summary=f"CI blocker added to ticket #{tid}: {name} failed",
                )
            elif outcome.resolved:
                await log_activity(
                    db,
                    event_type="ticket.blocker_resolved",
                    entity_type="ticket",
                    entity_id=tid,
                    agent_id=None,
                    project_id=ticket["project_id"],
                    old_value=f"CI '{name}' failed",
                    new_value=None,
                    summary=f"CI blocker resolved on ticket #{tid}: {name} passed",
                )

        await db.commit()

    return {
        "event": "check_run",
        "conclusion": conclusion,
        "check_name": name,
        "tickets_matched": matched_tickets,
    }


# ---------------------------------------------------------------------------
# Main webhook endpoint
# ---------------------------------------------------------------------------


@router.post("/github")
async def github_webhook(request: Request):
    """Receive and process GitHub webhook payloads.

    Supports push, pull_request, and check_run events.
    Optionally validates HMAC-SHA256 signature if GITHUB_WEBHOOK_SECRET is set.
    """
    body = await request.body()

    # Signature verification (optional)
    secret = os.getenv("GITHUB_WEBHOOK_SECRET", "")
    if secret:
        signature = request.headers.get("X-Hub-Signature-256", "")
        if not signature:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Missing X-Hub-Signature-256 header",
            )
        if not _verify_signature(body, signature, secret):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid webhook signature",
            )

    try:
        payload = json.loads(body)
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Body must be a JSON object. Set the webhook's content type to application/json.",
        )

    delivery_id = request.headers.get("X-GitHub-Delivery", "")
    event = request.headers.get("X-GitHub-Event", "")

    logger.info(f"GitHub webhook received: event={event}")

    if event == "push":
        result = await _handle_push(payload, delivery_id)
    elif event == "pull_request":
        result = await _handle_pull_request(payload, delivery_id)
    elif event == "check_run":
        result = await _handle_check_run(payload, delivery_id)
    elif event == "ping":
        return {"status": "ok", "event": "ping", "zen": payload.get("zen", "")}
    else:
        return {"status": "ok", "event": event, "message": "Event type not handled"}

    return {"status": "ok", **result}

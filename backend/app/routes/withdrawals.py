"""
Agent Board — Ticket withdrawal routes.

POST /{ticket_id}/withdraw          — withdraw a ticket (opens cleanup follow-up when work exists)
POST /{ticket_id}/withdrawal-checks — record verification checks for a cleanup follow-up ticket
GET  /{ticket_id}/withdrawal        — inspect withdrawal / cleanup status for a ticket
"""

from __future__ import annotations

from typing import Optional

import aiosqlite
from fastapi import APIRouter, Depends, status
from pydantic import BaseModel

from app.database import get_db
from app.middleware.auth import require_auth
from app.services.withdrawal_service import (
    get_ticket_withdrawal_info,
    record_withdrawal_checks,
    withdraw_ticket,
)

router = APIRouter()


class TicketWithdrawRequest(BaseModel):
    reason: Optional[str] = None
    must_remove: Optional[list[str]] = None
    must_keep: Optional[list[str]] = None
    assignee_id: Optional[int] = None
    priority: Optional[str] = None


class WithdrawalChecksRequest(BaseModel):
    must_remove_verified: Optional[bool] = None
    must_remove_note: Optional[str] = None
    must_keep_verified: Optional[bool] = None
    must_keep_note: Optional[str] = None


async def _safe_broadcast(event: str, payload: dict) -> None:
    try:
        from app.realtime import broadcast

        await broadcast(event, payload)
    except Exception:
        pass


@router.post("/{ticket_id}/withdraw", status_code=status.HTTP_200_OK)
async def withdraw_ticket_endpoint(
    ticket_id: int,
    body: Optional[TicketWithdrawRequest] = None,
    db: aiosqlite.Connection = Depends(get_db),
    _current=Depends(require_auth),
):
    payload = body or TicketWithdrawRequest()
    result = await withdraw_ticket(
        db,
        ticket_id,
        reason=payload.reason,
        must_remove=payload.must_remove,
        must_keep=payload.must_keep,
        assignee_id=payload.assignee_id,
        priority=payload.priority,
    )

    await _safe_broadcast(
        "ticket.updated",
        {"ticket_id": ticket_id, "status": "cancelled"},
    )
    if result["followup_created"] and result["followup_ticket"]:
        await _safe_broadcast(
            "ticket.created",
            {
                "ticket_id": result["followup_ticket"]["id"],
                "parent_id": ticket_id,
            },
        )

    return result


@router.post("/{ticket_id}/withdrawal-checks", status_code=status.HTTP_200_OK)
async def update_withdrawal_checks_endpoint(
    ticket_id: int,
    body: WithdrawalChecksRequest,
    db: aiosqlite.Connection = Depends(get_db),
    _current=Depends(require_auth),
):
    result = await record_withdrawal_checks(
        db,
        ticket_id,
        must_remove_verified=body.must_remove_verified,
        must_remove_note=body.must_remove_note,
        must_keep_verified=body.must_keep_verified,
        must_keep_note=body.must_keep_note,
    )
    await _safe_broadcast(
        "ticket.updated",
        {"ticket_id": ticket_id, "ready_to_close": result["ready_to_close"]},
    )
    return result


@router.get("/{ticket_id}/withdrawal")
async def get_withdrawal_info_endpoint(
    ticket_id: int,
    db: aiosqlite.Connection = Depends(get_db),
):
    return await get_ticket_withdrawal_info(db, ticket_id)

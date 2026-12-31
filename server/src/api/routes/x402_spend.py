"""Authenticated spend ledger and human approval proposals.

Chat may request or inspect a limit change. Only independent custody approval
and a verified server acknowledgment activate it; the legacy reset returns 410.
"""
from __future__ import annotations

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from src.services import spend_service, spending_approval_service, wallet_status_service
from src.shared.auth.dependency import require_api_key


class SpendResetRequest(BaseModel):
    """What a human authorizes when they top the budget up."""

    cap_usd: float | None = Field(
        None,
        ge=0,
        description=(
            "New budget in dollars for the period being started. Omit to keep "
            "the current size. Recorded as the amount a human authorized, and "
            "it overrides X402_SPEND_CAP_USD from here on."
        ),
    )

router = APIRouter(
    prefix="/x402/spend",
    tags=["x402"],
    dependencies=[Depends(require_api_key)],
)


@router.get("", summary="Outbound x402 spend budget")
async def get_spend_status() -> dict:
    """Agent-wide budget and configured default payer (authenticated metadata)."""
    snapshot = await anyio.to_thread.run_sync(wallet_status_service.get_snapshot)
    return {**snapshot['budget'], "payer": snapshot['payer'], "budget_scope": "agent"}


@router.get("/payments", summary="Outbound x402 payment ledger")
async def list_spend_payments(
    limit: int = Query(50, ge=1, le=500, description="Rows to return, newest first."),
    period_id: int | None = Query(
        None,
        description="Restrict to one budget period. Omit for every payment ever authorized.",
    ),
) -> dict:
    """One row per payment AUTHORIZATION, newest first.

    Authorizations, not settlements: a row appears the moment the agent
    signs, and is marked `settled` or `released` once the outcome is known.
    See `spend_service` for why the budget is counted that way.
    """
    payments = spend_service.list_payments(limit=limit, period_id=period_id)
    return {"payments": payments, "count": len(payments)}


@router.post("/reset", summary="Retired budget reset (independent approval required)")
async def reset_spend_cap(body: SpendResetRequest | None = None) -> dict:
    """Retired: an agent API credential is not human payment consent."""
    raise HTTPException(status_code=410, detail="Chat cannot approve or reset wallet spending. Request a spending-limit change and review it in the protected approval screen.")


class SpendingLimitRequest(BaseModel):
    approval_id: str = Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
    total_limit_usdc: str = Field(max_length=32)


@router.post("/approvals", summary="Request human approval of a total lifetime spending limit")
async def request_spending_limit(body: SpendingLimitRequest) -> dict:
    return spending_approval_service.propose(body.approval_id, body.total_limit_usdc)


@router.get("/approvals", summary="Read custody policy and pending approval status")
async def spending_limit_status(approval_id: str | None = None) -> dict:
    return spending_approval_service.status(approval_id)

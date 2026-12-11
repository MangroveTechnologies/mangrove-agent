"""Authenticated client-side channel setup; no server billing or collection here."""
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, StrictStr, field_validator

from src.services import batch_payment_service
from src.shared.auth.dependency import require_api_key

router = APIRouter(prefix='/x402/channel', tags=['x402'], dependencies=[Depends(require_api_key)])


class PrepareDeposit(BaseModel):
    top_up: bool = False
    amount_usdc: StrictStr | None = None

    @field_validator('amount_usdc')
    @classmethod
    def valid_amount(cls, value):
        from src.services.batch_channels import ChannelUnavailable
        try:
            batch_payment_service.deposit_amount(value)
        except ChannelUnavailable as exc:
            raise ValueError(str(exc)) from exc
        return value


@router.get('')
def channel_status():
    return batch_payment_service.status()


@router.post('/deposit/prepare')
def prepare_deposit(body: PrepareDeposit):
    return batch_payment_service.prepare_deposit(top_up=body.top_up, amount_usdc=body.amount_usdc)


@router.post('/deposit/{deposit_id}/submit')
def submit_deposit(deposit_id: UUID):
    # Ordinary local API authentication is not deposit authorization. Custody
    # requires the independent administrator's exact approval before signing.
    return batch_payment_service.submit_deposit(str(deposit_id))


@router.get('/deposit/{deposit_id}/approval')
def deposit_approval_status(deposit_id: UUID):
    return batch_payment_service.deposit_approval_status(str(deposit_id))


class PrepareWithdrawal(BaseModel):
    channel_id: str
    action: str
    amount_micro_usd: str | None = None


@router.post('/withdrawal/prepare')
def prepare_withdrawal(body: PrepareWithdrawal):
    return batch_payment_service.prepare_withdrawal(body.channel_id, body.action, body.amount_micro_usd)


class PrepareRefund(BaseModel):
    channel_id: str


@router.post('/refund/prepare')
def prepare_refund(body: PrepareRefund):
    return batch_payment_service.prepare_refund(body.channel_id)


@router.post('/refund/{refund_id}/submit')
def submit_refund(refund_id: UUID):
    return batch_payment_service.submit_refund(str(refund_id))


@router.post('/deposit/{deposit_id}/expire')
def expire_deposit(deposit_id: UUID):
    return batch_payment_service.expire_deposit(str(deposit_id))

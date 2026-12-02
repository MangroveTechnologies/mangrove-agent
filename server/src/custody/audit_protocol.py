"""Public device audit contract. Device signatures do not attest human/OS identity."""
from __future__ import annotations

import hashlib
import json
import re
from uuid import UUID

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

EVENT_DOMAIN = 'Mangrove custody audit event v1\n'
ACK_DOMAIN = 'Mangrove custody audit acknowledgment v1\n'
ENROLLMENT_DOMAIN = 'Mangrove custody enrollment v1\n'
ACTIONS = {
    'installation': {'approved', 'completed', 'failed'},
    'wallet_create': {'approved', 'completed', 'failed'},
    'wallet_import': {'approved', 'completed', 'failed'},
    'wallet_backup': {'display_approved', 'confirmed', 'failed'},
    'escrow_deposit': {'approved', 'rejected', 'failed'},
    'policy_enrollment': {'approved', 'completed', 'failed'},
}
DETAILS = {
    'installation': {'platform', 'source_revision', 'consent_version'},
    'wallet_create': {'chain', 'network', 'chain_id', 'address'},
    'wallet_import': {'chain', 'network', 'chain_id', 'address'},
    'wallet_backup': {'address'},
    'escrow_deposit': {'request_digest', 'wallet_address', 'chain_id', 'amount_micro_usd', 'recipient'},
    'policy_enrollment': {'request_digest', 'wallet_address', 'chain_id', 'amount_micro_usd', 'recipient'},
}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False)


def revision(value):
    return hashlib.sha256(canonical(value).encode('ascii')).hexdigest()


def valid_uuid(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def validate_event(event):
    if not isinstance(event, dict) or set(event) != {'id', 'action_id', 'at', 'action', 'outcome', 'details'}:
        raise ValueError('Invalid public audit fields')
    if not valid_uuid(event['id']) or not valid_uuid(event['action_id']):
        raise ValueError('Invalid audit identity')
    if type(event['at']) is not int or not 0 < event['at'] < 2**53:
        raise ValueError('Invalid audit time')
    action = event['action']
    if not isinstance(action, str) or action not in ACTIONS or not isinstance(event['outcome'], str) or event['outcome'] not in ACTIONS[action]:
        raise ValueError('Invalid audit action')
    details = event['details']
    if not isinstance(details, dict) or not details or set(details) - DETAILS[action]:
        raise ValueError('Invalid public audit details')
    for key, value in details.items():
        valid = False
        if key in {'address', 'wallet_address', 'recipient'}:
            valid = isinstance(value, str) and bool(re.fullmatch(r'0x[0-9a-fA-F]{40}', value))
        elif key == 'chain':
            valid = value == 'evm'
        elif key == 'network':
            valid = value in ('testnet', 'mainnet')
        elif key == 'chain_id':
            valid = type(value) is int and value in (8453, 84532)
        elif key == 'amount_micro_usd':
            valid = type(value) is int and 0 <= value <= 1_000_000_000_000
        elif key == 'request_digest':
            valid = isinstance(value, str) and bool(re.fullmatch(r'[0-9a-f]{64}', value))
        elif key == 'source_revision':
            valid = isinstance(value, str) and bool(re.fullmatch(r'[0-9a-f]{40,64}', value))
        elif key == 'platform':
            valid = value in ('darwin', 'linux', 'win32')
        elif key == 'consent_version':
            valid = type(value) is int and value == 1
        if not valid:
            raise ValueError('Invalid public audit detail')
    required = {'wallet_backup': {'address'}, 'escrow_deposit': {'request_digest'},
                'policy_enrollment': {'request_digest'}, 'installation': {'platform', 'consent_version'},
                'wallet_create': {'chain', 'network', 'chain_id'}, 'wallet_import': {'chain', 'network', 'chain_id'}}[action]
    if not required <= set(details):
        raise ValueError('Missing public audit detail')
    return event


def verify(envelope, origin):
    if not isinstance(envelope, dict) or set(envelope) != {'version', 'device_id', 'public_key', 'service_origin', 'event', 'signature'}:
        raise ValueError('Invalid audit envelope')
    if type(envelope['version']) is not int or envelope['version'] != 1 or envelope['service_origin'] != origin:
        raise ValueError('Invalid audit destination')
    public = envelope['public_key']
    signature = envelope['signature']
    if not isinstance(public, str) or not re.fullmatch(r'[0-9a-f]{64}', public):
        raise ValueError('Invalid device public key')
    if envelope['device_id'] != hashlib.sha256(bytes.fromhex(public)).hexdigest():
        raise ValueError('Invalid device identity')
    if not isinstance(signature, str) or not re.fullmatch(r'[0-9a-f]{128}', signature):
        raise ValueError('Invalid device signature')
    validate_event(envelope['event'])
    body = {k: v for k, v in envelope.items() if k != 'signature'}
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(public)).verify(bytes.fromhex(signature),
            (EVENT_DOMAIN + canonical(body)).encode('ascii'))
    except InvalidSignature:
        raise ValueError('Invalid device signature') from None
    return body

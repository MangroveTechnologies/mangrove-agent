"""Real synthetic Ed25519 proofs for the public audit contract; no wallet keys."""
import copy
import hashlib
import json

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from src.custody import audit_protocol as protocol

ORIGIN = 'https://approvals.example'
EVENT_ID = '12345678-1234-1234-1234-123456789abc'
ACTION_ID = 'abcdef12-1234-1234-1234-123456789abc'
ADDRESS = '0x' + '11' * 20
PUBLIC_EVENTS = [
    ('installation', 'completed', {'platform': 'darwin', 'consent_version': 1}),
    ('wallet_create', 'completed', {'chain': 'evm', 'network': 'testnet', 'chain_id': 84532, 'address': ADDRESS}),
    ('wallet_import', 'approved', {'chain': 'evm', 'network': 'mainnet', 'chain_id': 8453}),
    ('wallet_backup', 'confirmed', {'address': ADDRESS}),
    ('escrow_deposit', 'approved', {'request_digest': 'a' * 64, 'amount_micro_usd': 1}),
    ('policy_enrollment', 'approved', {'request_digest': 'b' * 64, 'wallet_address': ADDRESS}),
]


def event(action='wallet_backup', outcome='confirmed', details=None):
    return dict(id=EVENT_ID, action_id=ACTION_ID, at=1_800_000_000, action=action,
                outcome=outcome, details={'address': ADDRESS} if details is None else details)


def envelope(value, *, domain='Mangrove custody audit event v1\n', signing_key=None):
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes_raw()
    body = dict(version=1, device_id=hashlib.sha256(public).hexdigest(), public_key=public.hex(),
                service_origin=ORIGIN, event=value)
    # Encode the reference wire contract independently of the production helper.
    wire = json.dumps(body, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False)
    signature = (signing_key or key).sign((domain + wire).encode('ascii')).hex()
    return {**body, 'signature': signature}


@pytest.mark.parametrize('action,outcome,details', PUBLIC_EVENTS)
def test_public_events_verify_without_mutating_input(action, outcome, details):
    signed = envelope(event(action, outcome, details))
    before = copy.deepcopy(signed)
    body = protocol.verify(signed, ORIGIN)
    assert body == {k: v for k, v in signed.items() if k != 'signature'}
    assert signed == before
    expected = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('ascii')).hexdigest()
    assert protocol.revision(body) == expected


@pytest.mark.parametrize('change', ['version', 'origin', 'device', 'key', 'event', 'signature', 'extra', 'missing'])
def test_tampered_envelope_never_verifies(change):
    signed = envelope(event())
    if change == 'version':
        signed['version'] = True
    elif change == 'origin':
        signed['service_origin'] = 'https://other.example'
    elif change == 'device':
        signed['device_id'] = '0' * 64
    elif change == 'key':
        signed['public_key'] = Ed25519PrivateKey.generate().public_key().public_bytes_raw().hex()
    elif change == 'event':
        signed['event']['outcome'] = 'display_approved'
    elif change == 'signature':
        signed['signature'] = '0' * 128
    elif change == 'extra':
        signed['unknown'] = 'never-accept'
    else:
        del signed['event']
    with pytest.raises(ValueError):
        protocol.verify(signed, ORIGIN)


@pytest.mark.parametrize('domain', ['', 'Mangrove custody audit acknowledgment v1\n', 'Mangrove custody enrollment v1\n'])
def test_signature_domains_cannot_be_substituted(domain):
    with pytest.raises(ValueError, match='signature'):
        protocol.verify(envelope(event(), domain=domain), ORIGIN)


def test_wrong_private_key_cannot_authenticate_claimed_device():
    signed = envelope(event(), signing_key=Ed25519PrivateKey.generate())
    with pytest.raises(ValueError, match='signature'):
        protocol.verify(signed, ORIGIN)


@pytest.mark.parametrize('action,outcome,details', PUBLIC_EVENTS)
def test_even_authentically_signed_events_cannot_include_secret_fields(action, outcome, details):
    signed = envelope(event(action, outcome, {**details, 'private_key': 'synthetic-never-export'}))
    with pytest.raises(ValueError, match='details') as error:
        protocol.verify(signed, ORIGIN)
    assert 'synthetic-never-export' not in str(error.value)


@pytest.mark.parametrize('field,value', [('id', 'bad'), ('action_id', None), ('at', True), ('at', 0),
    ('at', -1), ('at', 2**53), ('action', 'sign'), ('outcome', 'arbitrary'), ('details', {}), ('details', [])])
def test_invalid_event_fields_are_rejected(field, value):
    payload = event()
    payload[field] = value
    with pytest.raises(ValueError):
        protocol.verify(envelope(payload), ORIGIN)


@pytest.mark.parametrize('details', [
    {'chain': 'evm', 'network': 'testnet'},
    {'chain': 'evm', 'network': 'testnet', 'chain_id': True},
    {'chain': 'evm', 'network': 'testnet', 'chain_id': 1},
    {'chain': 'evm', 'network': 'unknown', 'chain_id': 84532},
    {'chain': 'evm', 'network': 'testnet', 'chain_id': 84532, 'address': 'private'},
])
def test_wallet_events_require_bounded_public_terms(details):
    with pytest.raises(ValueError):
        protocol.verify(envelope(event('wallet_create', 'approved', details)), ORIGIN)


@pytest.mark.parametrize('amount', [True, -1, 1.5, '1', 1_000_000_000_001])
def test_audit_amounts_require_bounded_integers(amount):
    payload = event('escrow_deposit', 'approved', {'request_digest': 'a' * 64, 'amount_micro_usd': amount})
    with pytest.raises(ValueError):
        protocol.verify(envelope(payload), ORIGIN)


@pytest.mark.parametrize('amount', [0, 1_000_000_000_000])
def test_audit_amount_boundaries_are_preserved(amount):
    payload = event('escrow_deposit', 'approved', {'request_digest': 'a' * 64, 'amount_micro_usd': amount})
    assert protocol.verify(envelope(payload), ORIGIN)['event']['details']['amount_micro_usd'] == amount


@pytest.mark.parametrize('value', [None, True, 1, [], {}, EVENT_ID.upper(), 'not-a-uuid'])
def test_uuid_validation_refuses_noncanonical_ids(value):
    assert protocol.valid_uuid(value) is False


@pytest.mark.parametrize('value', [float('nan'), float('inf'), -float('inf')])
def test_canonical_encoding_refuses_nonfinite_numbers(value):
    with pytest.raises(ValueError):
        protocol.canonical({'amount': value})

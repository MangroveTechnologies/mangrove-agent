"""Bounded, wallet-scoped keyset pagination for protected request history."""
import re


def scope(wallet_address, chain_id, before=None):
    if (not isinstance(wallet_address, str) or not re.fullmatch(r'0x[0-9a-fA-F]{40}', wallet_address)
            or type(chain_id) is not int or chain_id <= 0
            or (before is not None and (type(before) is not int or not 0 < before < 2**63))):
        raise ValueError('Invalid history scope or cursor')
    return wallet_address.lower(), chain_id, before or 2**63 - 1


def page(rows, resolve):
    return {'records': [resolve(row[0]) for row in rows[:50]],
            'next': rows[49][1] if len(rows) > 50 else None}

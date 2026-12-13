"""Finalized provenance for external escrow, never spending authorization.

An imported wallet can have real escrow without custody's original approval
journal. Preserve its entire observed allocation; attach evidence separately
instead of manufacturing an approved deposit or offsetting signing exposure.
"""


def initialize(db):
    db.execute('CREATE TABLE IF NOT EXISTS allowance_external_provenance ('
               'channel_id TEXT PRIMARY KEY, amount TEXT NOT NULL, evidence TEXT NOT NULL)')


def verified(allocation, parts, body):
    """Display attribution only; callers must independently enforce freshness."""
    result = {}
    for item in body['channels']:
        channel = item['channelId'].lower()
        row = allocation.db.execute('SELECT amount FROM allowance_external_provenance WHERE channel_id=?',
                                    (channel,)).fetchone()
        observed = allocation.db.execute('SELECT amount FROM allowance_observed_channels WHERE channel_id=?',
                                         (channel,)).fetchone()
        # New funding, returns or overlapping local records need fresh evidence.
        # Never use historical provenance to explain a different observation.
        if (row and observed and int(row[0]) == int(observed[0]) == int(item['balance'])
                and not parts['known_funded'].get(channel, 0)):
            result[channel] = int(row[0])
    return result

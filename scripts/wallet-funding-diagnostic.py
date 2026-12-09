"""Read-only public funding identities; run with the service's Python runtime.

Projects individual public fields in SQL: never fetch signature-bearing payloads.
"""
import json
import re
import sys

from MangroveAI.utils.db_utils import DatabaseUtils

wallet = sys.argv[1] if len(sys.argv) == 2 else ''
if not re.fullmatch(r'0x[0-9a-fA-F]{40}', wallet):
    raise SystemExit('Supply the public wallet address.')
sql = """
SELECT jsonb_build_object(
 'journal_scope', md5(namespace),
 'operation_id', operation_id,
 'state', state,
 'funding_phase', funding_phase,
 'network', requirements->>'network',
 'context_channel', request_context->>'channel_id',
 'voucher_channel', payload#>>'{payload,voucher,channelId}',
 'channel_config', payload#>'{payload,channelConfig}',
 'deposit_amount', payload#>>'{payload,deposit,amount}',
 'authorization_salt', payload#>>'{payload,deposit,authorization,erc3009Authorization,salt}',
 'valid_after', payload#>>'{payload,deposit,authorization,erc3009Authorization,validAfter}',
 'valid_before', payload#>>'{payload,deposit,authorization,erc3009Authorization,validBefore}',
 'transaction', receipt->>'transaction',
 'evidence_transaction', funding_evidence->>'transaction',
 'evidence_block', funding_evidence->>'blockNumber',
 'created_at', created_at
)
FROM x402_batch_operations
WHERE lower(payload#>>'{payload,channelConfig,payer}')=%s
  AND payload#>>'{payload,type}'='deposit'
ORDER BY created_at, operation_id
LIMIT 101
"""
with DatabaseUtils.db_connect() as conn, conn.transaction():
    conn.execute('SET TRANSACTION READ ONLY')
    conn.execute("SET LOCAL statement_timeout = '10s'")
    rows = conn.execute(sql, (wallet.lower(),)).fetchall()
if len(rows) > 100:
    raise SystemExit('More than 100 funding records; narrow the diagnostic.')
print(json.dumps({'wallet': wallet.lower(), 'funding_records': [r[0] for r in rows]}, indent=2))

"""Human-only custody administration. This module has no network listener."""
from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import re
import sqlite3
import sys
import warnings
from pathlib import Path

from src.custody.bootstrap import initialize
from src.custody.policy import Policy, digest
from src.custody.transport import check_ancestors, check_owned_path

EXTERNAL_CUSTODY = "external-custody"
_PUBLIC_ADDRESS = {
    "evm": re.compile(r"0x[0-9a-fA-F]{40}"),
    "xrpl": re.compile(r"r[1-9A-HJ-NP-Za-km-z]{24,34}"),
}


def terminal_text(value) -> str:
    """Render untrusted text for the administrator terminal with control characters escaped."""
    text = value if isinstance(value, str) else str(value)
    if text.isascii() and text.isprintable():
        return text
    return repr(text)


def _public_address(row) -> str | None:
    """Return the row's address only when it is a well-formed address for its chain."""
    address, pattern = row["address"], _PUBLIC_ADDRESS.get(row["chain"])
    if isinstance(address, str) and pattern and pattern.fullmatch(address):
        return address
    return None


def require_terminal():
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("Custody administration requires the independent human administrator's terminal")
    # A TTY alone is not human authentication. The OS identity and separately
    # controlled privilege transition into this UID are the authority.


def migrate(legacy_db: Path, legacy_key: Path, settings: dict) -> dict:
    """Reencrypt a protected stopped-installation snapshot; never return plaintext.

    Backup confirmations are not copied: the legacy flag was settable with
    ordinary agent authority, so each migrated wallet needs a new
    confirm-backup by the custody administrator.

    Rows whose ``encryption_method`` is ``external-custody`` hold no agent
    ciphertext; their key is already held outside the agent database. They are
    skipped and listed under ``skipped`` with reason ``already_external_custody``.
    A skipped row whose address is not a well-formed public address for its
    chain is listed with reason ``invalid_address`` and its ``repr()`` form,
    never the raw database value.
    Any other unexpected encryption method aborts before a wallet is written.
    """
    import os

    from cryptography.fernet import Fernet

    from src.services.wallet_manager import _derive_address, _xrpl_wallet
    from src.shared.crypto.fernet import encrypt
    from src.shared.db.sqlite import get_connection

    for path in (legacy_db, legacy_key):
        check_owned_path(path, owner=os.geteuid(), private=True)
        check_ancestors(path.parent, allowed_owners={0, os.geteuid()})
    original = sqlite3.connect(f"file:{legacy_db}?mode=ro", uri=True)
    original.row_factory = sqlite3.Row
    rows = original.execute("SELECT * FROM wallets").fetchall()
    original.close()
    source_key = Fernet(legacy_key.read_bytes().strip())
    prepared, receipt, skipped = [], [], []
    for row in rows:
        if row["encryption_method"] == EXTERNAL_CUSTODY:
            address = _public_address(row)
            skipped.append({"address": address, "reason": "already_external_custody"} if address else
                           {"address": repr(row["address"]), "reason": "invalid_address"})
            continue
        if row["encryption_method"] != "fernet-v1":
            raise ValueError("Unexpected legacy wallet encryption; no migration was committed")
        plaintext = source_key.decrypt(bytes(row["encrypted_secret"])).decode()
        try:
            derived = _xrpl_wallet(plaintext).classic_address if row["chain"] == "xrpl" else _derive_address(plaintext)
            if derived.lower() != row["address"].lower():
                raise ValueError("Legacy wallet identity mismatch")
            prepared.append((dict(row), encrypt(plaintext.encode())))
            receipt.append({"address": row["address"], "ciphertext_sha256": hashlib.sha256(bytes(row["encrypted_secret"])).hexdigest()})
        finally:
            del plaintext
    result = {"version": 1, "wallets": receipt, "skipped": skipped}
    receipt_path = Path(settings["state_dir"]) / "migration-receipt.json"
    if receipt_path.exists() and json.loads(receipt_path.read_text()) != result:
        raise ValueError("A different migration receipt exists; no wallet mutation was committed")
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        for row, ciphertext in prepared:
            previous = conn.execute("SELECT * FROM wallets WHERE address=?", (row["address"],)).fetchone()
            if previous:
                # Resume a crash after database commit but before receipt rename.
                # Verify the existing encrypted key and public identity instead of
                # overwriting an already migrated wallet or generating a new one.
                from src.services.wallet_manager import _load_secret
                current = _load_secret(row["address"])
                try:
                    actual = _xrpl_wallet(current).classic_address if previous["chain"] == "xrpl" else _derive_address(current)
                    if (actual.lower() != row["address"].lower() or previous["chain"] != row["chain"]
                            or previous["network"] != row["network"]):
                        raise ValueError("Existing custody wallet does not match migration")
                finally:
                    del current
                continue
            row["encrypted_secret"] = ciphertext
            # Ordinary agent authority could set the legacy flag, so the custody
            # administrator confirms each migrated backup again.
            row["backup_confirmed_at"] = None
            columns = [name for name in ("id", "address", "chain", "network", "chain_id", "encrypted_secret",
                                         "encryption_method", "label", "created_at", "metadata_json", "backup_confirmed_at") if name in row]
            conn.execute("INSERT INTO wallets(" + ",".join(columns) + ") VALUES(" + ",".join("?" for _ in columns) + ")", tuple(row[name] for name in columns))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    # The receipt is protected by the custody UID and contains no key/ciphertext.
    temporary = receipt_path.with_suffix(".pending")
    temporary.unlink(missing_ok=True)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as output:
        json.dump(result, output)
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, receipt_path)
    return result


def print_migration_result(result: dict) -> None:
    for item in result["skipped"]:
        print("Skipped " + terminal_text(item["address"]) + ": " + terminal_text(item["reason"]))
    print("Migrated " + str(len(result["wallets"])) + " wallets. Original snapshots and any other backups still contain recoverable secrets.")
    print("Backup confirmations were not carried over. Verify each wallet's backup, then run confirm-backup ADDRESS for it.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    sub = parser.add_subparsers(dest="action", required=True)
    for action in ("backup", "confirm-backup"):
        item = sub.add_parser(action)
        item.add_argument("address")
    item = sub.add_parser("import")
    item.add_argument("--chain", choices=["evm", "xrpl"], default="evm")
    item.add_argument("--network", choices=["testnet", "mainnet", "devnet"], default="testnet")
    item.add_argument("--chain-id", type=int, default=84532)
    item.add_argument("--label")
    sub.add_parser("approval-screen")
    item = sub.add_parser("migrate")
    item.add_argument("--legacy-db", type=Path, required=True)
    item.add_argument("--legacy-master-key", type=Path, required=True)
    item = sub.add_parser("approve-marketplace")
    item.add_argument("request_file", type=Path)
    item = sub.add_parser("approve-escrow-deposit")
    item.add_argument("request_file", type=Path)
    item = sub.add_parser("sign-escrow-withdrawal")
    item.add_argument("request_file", type=Path)
    args = parser.parse_args()
    if args.action != "approval-screen":
        require_terminal()
    settings = initialize(args.config)
    from src.services import wallet_manager

    if args.action == "approval-screen":
        from src.custody.approval_ui import launch
        launch(settings)
    elif args.action == "backup":
        from src.custody.terminal import display_wallet_backup

        display_wallet_backup(args.address)
    elif args.action == "confirm-backup":
        print("Wallet: " + terminal_text(args.address))
        if input("Type BACKED UP only after securely saving the secret: ") != "BACKED UP":
            raise ValueError("Backup confirmation cancelled")
        wallet_manager.confirm_backup(args.address)
        print("Backup confirmed; no payment was made.")
    elif args.action == "import":
        if input("Type BACKED UP only if this wallet secret is already saved outside the agent: ") != "BACKED UP":
            raise ValueError("Import cancelled; independent backup was not confirmed")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            secret = getpass.getpass("Wallet secret (hidden, never paste in chat): ")
        try:
            token = wallet_manager.stash_external_secret(secret)
        finally:
            del secret
        result = wallet_manager.import_wallet(token, chain=args.chain, network=args.network,
                                              chain_id=args.chain_id, label=args.label)
        print("Imported wallet: " + terminal_text(result.address))
    elif args.action == "migrate":
        if input("Type MIGRATE STOPPED SNAPSHOT after stopping the legacy agent and protecting its recovery copies: ") != "MIGRATE STOPPED SNAPSHOT":
            raise ValueError("Migration cancelled")
        print_migration_result(migrate(args.legacy_db, args.legacy_master_key, settings))
    elif args.action == 'sign-escrow-withdrawal':
        import os
        import time

        from eth_utils import keccak

        from src.custody.batch import validate_withdrawal

        request = json.loads(args.request_file.read_text())
        if set(request) != {'operation', 'arguments'} or request['operation'] != 'sign_batch_withdrawal':
            raise ValueError('Expected the complete escrow withdrawal request')
        validate_withdrawal(**request['arguments'])
        print(json.dumps(request, indent=2, sort_keys=True))
        print('This returns eligible escrow only to its original payer. Network gas is charged to that wallet.')
        if input('Type SIGN EXACT ESCROW WITHDRAWAL after checking the action, amount, delay and gas: ') != 'SIGN EXACT ESCROW WITHDRAWAL':
            raise ValueError('Withdrawal signing cancelled')
        policy = Policy(settings.get('policy', {}), Path(settings['state_dir']))
        policy.db.execute('INSERT OR REPLACE INTO approvals VALUES(?,?)', (digest(request), int(time.time())))
        policy.db.commit()
        signed = policy.sign(request['operation'], request['arguments'],
                             lambda: wallet_manager.sign_batch_withdrawal(**request['arguments']))
        transaction = '0x' + keccak(bytes.fromhex(signed[2:])).hex()
        output = Path(settings['state_dir']) / ('escrow-withdrawal-' + transaction[2:] + '.json')
        # Fixed private destination; no arbitrary agent-selected output path.
        if not output.exists():
            descriptor = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(descriptor, 'w') as stream:
                json.dump({'transactionHash': transaction, 'signedTransaction': signed}, stream)
                stream.flush()
                os.fsync(stream.fileno())
        print('Signed transaction saved privately: ' + str(output))
        print('No transaction was broadcast. Submit these exact bytes using your independent wallet/RPC tool.')
    elif args.action in {"approve-marketplace", "approve-escrow-deposit"}:
        request = json.loads(args.request_file.read_text())
        operation = "sign_marketplace_proof" if args.action == "approve-marketplace" else "sign_batch_payment"
        if request.get("operation") != operation or set(request) != {"operation", "arguments"}:
            raise ValueError("Expected a complete exact signing request")
        if operation == "sign_batch_payment":
            from src.custody.batch import validate

            if request["arguments"].get("primary_type") != "ReceiveWithAuthorization":
                raise ValueError("Only an escrow deposit can use this approval command")
            validate(**request["arguments"])
        print(json.dumps(request, indent=2, sort_keys=True))
        if input("Type APPROVE EXACT ACTION after checking every displayed wallet, action and argument: ") != "APPROVE EXACT ACTION":
            raise ValueError("Approval cancelled")
        policy = Policy(settings.get("policy", {}), Path(settings["state_dir"]))
        import time
        policy.db.execute("INSERT OR REPLACE INTO approvals VALUES(?,?)", (digest(request), int(time.time())))
        policy.db.commit()
        print("Exact action approved for ten minutes. No signature was created.")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("Custody administration refused or failed. No secret details are included in this error.") from None

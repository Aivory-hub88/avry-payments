#!/usr/bin/env python3
"""
One-off backfill: JSON wallet files -> billing.wallets / wallet_transactions.

    python scripts/migrate_wallets.py --source DIR           # report only
    python scripts/migrate_wallets.py --source DIR --apply   # import

DIR holds the `wallets/` and `wallet_transactions/` folders. Existing rows are
never overwritten and the files are never touched. Prints counts only.
"""

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def load(folder: Path) -> list:
    return [json.loads(path.read_text()) for path in sorted(folder.glob("*.json"))]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--apply", action="store_true", help="write to Postgres")
    args = parser.parse_args()

    # A wrong path must not look like an empty store.
    for name in ("wallets", "wallet_transactions"):
        if not (args.source / name).is_dir():
            print(f"{args.source / name} is not a directory")
            return 1

    wallets = load(args.source / "wallets")
    transactions = load(args.source / "wallet_transactions")
    print(f"found: {len(wallets)} wallet(s), {len(transactions)} transaction(s)")
    if not args.apply:
        print("dry run - nothing written (add --apply)")
        return 0

    from app.database import wallet_repo

    done = wallet_repo.import_legacy(wallets, transactions)
    print(f"imported: {done['wallets']} wallet(s), {done['transactions']} transaction(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""
Wallet balances and transactions in Postgres (billing.wallets,
billing.wallet_transactions).

Every balance change locks the wallet row and writes the transaction in the same
database transaction, so the balance and its audit trail cannot drift apart.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Dict, List, Optional, Tuple

from app.database import pg
from app.models.wallet import TransactionType, Wallet, WalletTransaction
from app.utils.id_generator import generate_id

_WALLET_COLUMNS = (
    "wallet_id", "user_id", "balance", "total_topup", "total_spent",
    "total_refunded", "currency", "is_active", "created_at", "updated_at",
    "last_transaction_at",
)
_TXN_COLUMNS = (
    "transaction_id", "user_id", "type", "amount", "balance_before",
    "balance_after", "description", "reference_id", "status", "metadata",
    "created_at", "updated_at",
)

# Which running total each transaction type feeds. Adjustments feed none.
_TOTAL_COLUMN = {
    TransactionType.TOPUP: "total_topup",
    TransactionType.PURCHASE: "total_spent",
    TransactionType.REFUND: "total_refunded",
}


def _plain(value):
    """Database values in the shapes the API has always returned."""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime) and value.tzinfo:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _row(columns, values) -> Dict:
    return {column: _plain(value) for column, value in zip(columns, values)}


def _select_wallet(cur, user_id: str) -> Optional[Dict]:
    cur.execute(
        f"SELECT {', '.join(_WALLET_COLUMNS)} FROM billing.wallets WHERE user_id = %s",
        (user_id,),
    )
    found = cur.fetchone()
    return _row(_WALLET_COLUMNS, found) if found else None


def _ensure_wallet(cur, user_id: str) -> None:
    cur.execute(
        "INSERT INTO billing.wallets (wallet_id, user_id) VALUES (%s, %s) "
        "ON CONFLICT (user_id) DO NOTHING",
        (generate_id("wallet"), user_id),
    )


def get(user_id: str) -> Optional[Wallet]:
    with pg.cursor() as cur:
        found = _select_wallet(cur, user_id)
    return Wallet(**found) if found else None


def get_or_create(user_id: str) -> Wallet:
    with pg.cursor() as cur:
        _ensure_wallet(cur, user_id)
        return Wallet(**_select_wallet(cur, user_id))


def apply(
    user_id: str,
    transaction_type: TransactionType,
    amount: float,
    description: str,
    reference_id: Optional[str],
    metadata: dict,
) -> Tuple[Optional[WalletTransaction], str]:
    """
    Move a balance and record why.

    Returns (transaction, "") or (None, reason) when the change is refused.
    A top-up whose reference was already credited returns that earlier
    transaction and changes nothing.
    """
    if transaction_type not in (*_TOTAL_COLUMN, TransactionType.ADJUSTMENT):
        return None, f"Unknown transaction type: {transaction_type}"
    value = Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    with pg.cursor() as cur:
        _ensure_wallet(cur, user_id)
        # Held until commit: concurrent changes to one wallet queue here, so the
        # duplicate check below also sees whatever the previous holder wrote.
        cur.execute(
            "SELECT balance FROM billing.wallets WHERE user_id = %s FOR UPDATE",
            (user_id,),
        )
        before = cur.fetchone()[0]

        if transaction_type == TransactionType.TOPUP and reference_id:
            cur.execute(
                f"SELECT {', '.join(_TXN_COLUMNS)} FROM billing.wallet_transactions "
                "WHERE type = 'topup' AND reference_id = %s",
                (reference_id,),
            )
            earlier = cur.fetchone()
            if earlier:
                return WalletTransaction(**_row(_TXN_COLUMNS, earlier)), ""

        if transaction_type == TransactionType.PURCHASE:
            if before < value:
                return None, "Insufficient wallet balance"
            after = before - value
        else:
            after = before + value

        total = _TOTAL_COLUMN.get(transaction_type)
        total_sql = f", {total} = {total} + %s" if total else ""
        cur.execute(
            "UPDATE billing.wallets SET balance = %s, updated_at = now(), "
            f"last_transaction_at = now(){total_sql} WHERE user_id = %s",
            (after, value, user_id) if total else (after, user_id),
        )
        cur.execute(
            "INSERT INTO billing.wallet_transactions "
            "(transaction_id, user_id, type, amount, balance_before, balance_after, "
            "description, reference_id, status, metadata) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'completed', %s) "
            f"RETURNING {', '.join(_TXN_COLUMNS)}",
            (
                generate_id("txn"), user_id, transaction_type.value, value, before,
                after, description, reference_id, json.dumps(metadata),
            ),
        )
        return WalletTransaction(**_row(_TXN_COLUMNS, cur.fetchone())), ""


def history(user_id: str, limit: int) -> List[Dict]:
    with pg.cursor() as cur:
        cur.execute(
            f"SELECT {', '.join(_TXN_COLUMNS)} FROM billing.wallet_transactions "
            "WHERE user_id = %s ORDER BY created_at DESC LIMIT %s",
            (user_id, max(0, limit)),
        )
        rows = [_row(_TXN_COLUMNS, values) for values in cur.fetchall()]
    for row in rows:
        for column in ("created_at", "updated_at"):
            row[column] = row[column].isoformat()
    return rows


def import_legacy(wallets: List[dict], transactions: List[dict]) -> Dict[str, int]:
    """
    Copy JSON-store records in. Existing rows are never overwritten, so a re-run
    (or a wallet that has moved since cutover) is left alone.
    """
    counts = {"wallets": 0, "transactions": 0}
    with pg.cursor() as cur:
        for key, table, columns, records in (
            ("wallets", "billing.wallets", _WALLET_COLUMNS, wallets),
            ("transactions", "billing.wallet_transactions", _TXN_COLUMNS, transactions),
        ):
            for record in records:
                values = []
                for column in columns:
                    value = record.get(column)
                    if column == "metadata":
                        value = json.dumps(value or {})
                    # The files hold naive UTC; say so, whatever the server's zone.
                    elif column.endswith("_at") and value:
                        value = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
                        value = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
                    values.append(value)
                cur.execute(
                    f"INSERT INTO {table} ({', '.join(columns)}) "
                    f"VALUES ({', '.join(['%s'] * len(columns))}) ON CONFLICT DO NOTHING",
                    values,
                )
                counts[key] += cur.rowcount
    return counts

"""
Wallet storage against a real Postgres.

Skipped unless PROMO_TEST_DATABASE_URL points at a throwaway database (the
wallet tables there are truncated).
"""
import os
from concurrent.futures import ThreadPoolExecutor

import pytest

DB = os.getenv("PROMO_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB, reason="PROMO_TEST_DATABASE_URL not set")


@pytest.fixture()
def wallet(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", DB)
    from app.database import pg
    from app.services.wallet_service import wallet_service

    with pg.cursor() as cur:
        cur.execute("TRUNCATE billing.wallets, billing.wallet_transactions")
    return wallet_service


def test_topup_purchase_and_history(wallet):
    assert wallet.topup_wallet("u1", 20.0, "order-1")[0]
    assert wallet.deduct_for_purchase("u1", 7.5, "thing", "p-1")[0]
    assert not wallet.deduct_for_purchase("u1", 100.0, "thing", "p-2")[0]

    stored = wallet.get_wallet("u1")
    assert (stored.balance, stored.total_topup, stored.total_spent) == (12.5, 20.0, 7.5)
    assert [t["type"] for t in wallet.get_transaction_history("u1")] == ["purchase", "topup"]


def test_one_order_credits_once_under_concurrency(wallet):
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: wallet.topup_wallet("u1", 5.0, "order-1"), range(8)))
    assert all(ok for ok, _, _ in results)
    assert wallet.get_wallet_balance("u1") == 5.0
    assert len(wallet.get_transaction_history("u1")) == 1


def test_failed_credit_is_not_reported_as_granted(wallet, monkeypatch):
    from app.services import entitlements

    monkeypatch.delenv("DATABASE_URL")
    ok, _ = entitlements._apply_wallet_topup("u1", "wallet_topup_5", 5.0, "order-1")
    assert not ok


def test_legacy_import_is_repeatable(wallet):
    from app.database import wallet_repo

    stamp = "2026-01-01T00:00:00"
    old_wallet = {
        "wallet_id": "w1", "user_id": "u1", "balance": 5.0, "total_topup": 5.0,
        "total_spent": 0.0, "total_refunded": 0.0, "currency": "USD",
        "is_active": True, "created_at": stamp, "updated_at": stamp,
        "last_transaction_at": None,
    }
    old_txn = {
        "transaction_id": "t1", "user_id": "u1", "type": "topup", "amount": 5.0,
        "balance_before": 0.0, "balance_after": 5.0, "description": "d",
        "reference_id": "order-1", "status": "completed", "metadata": {},
        "created_at": stamp, "updated_at": stamp,
    }
    assert wallet_repo.import_legacy([old_wallet], [old_txn]) == {"wallets": 1, "transactions": 1}
    assert wallet_repo.import_legacy([old_wallet], [old_txn]) == {"wallets": 0, "transactions": 0}
    assert wallet.get_wallet_balance("u1") == 5.0
    assert wallet.get_transaction_history("u1")[0]["created_at"] == stamp

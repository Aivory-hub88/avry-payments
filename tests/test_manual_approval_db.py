"""
Approving and rejecting manual payments, against a real Postgres.

Skipped unless PROMO_TEST_DATABASE_URL points at a throwaway database (the
billing tables there are truncated).
"""
import asyncio
import os
import time

import pytest
from fastapi import HTTPException

DB = os.getenv("PROMO_TEST_DATABASE_URL")
pytestmark = [
    pytest.mark.skipif(not DB, reason="PROMO_TEST_DATABASE_URL not set"),
    pytest.mark.asyncio,
]
ADMIN = {"user_id": "admin1", "account_type": "superadmin"}


@pytest.fixture()
def env(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", DB)
    from app.database import payment_repo, pg
    from app.services import entitlements, notifications

    with pg.cursor() as cur:
        cur.execute("TRUNCATE billing.payment_orders")
    state = {"up": True, "grants": 0}

    async def fake_grant(**kw):
        state["grants"] += 1
        await asyncio.sleep(0.2)  # stands in for the call to avry-backend
        return state["up"], "granted" if state["up"] else "backend down"

    async def fake_notify(record, detail):
        pass

    monkeypatch.setattr(entitlements, "apply_entitlement", fake_grant)
    monkeypatch.setattr(notifications, "payment_settled", fake_notify)
    payment_repo.create({
        "order_id": "m1", "payment_id": "p1", "user_id": "c1", "product": "business",
        "amount": 50.0, "amount_idr": 800000, "status": "awaiting_verification",
        "payment_method": "manual_bank_transfer",
    })
    return payment_repo, state


async def _together(*calls):
    """Run the calls at once; returns their results and the loop's longest freeze."""
    freeze, running = 0.0, True

    async def heartbeat():
        nonlocal freeze
        last = time.monotonic()
        while running:
            await asyncio.sleep(0.01)
            now = time.monotonic()
            freeze, last = max(freeze, now - last), now

    beat = asyncio.create_task(heartbeat())
    results = await asyncio.gather(*calls, return_exceptions=True)
    running = False
    await beat
    return results, freeze


async def test_double_click_grants_once_without_freezing_the_service(env):
    from app.routes.payment import approve_manual_payment as approve

    repo, state = env
    (first, second), freeze = await _together(approve("m1", None, ADMIN), approve("m1", None, ADMIN))
    assert first["granted"] and second["already_granted"]
    assert state["grants"] == 1 and repo.find_by_order_id("m1")["status"] == "paid"
    assert freeze < 1


async def test_reject_during_an_approval_is_refused(env):
    from app.routes.payment import approve_manual_payment, reject_manual_payment

    repo, _ = env
    (_, refused), freeze = await _together(
        approve_manual_payment("m1", None, ADMIN), reject_manual_payment("m1", None, ADMIN)
    )
    assert isinstance(refused, HTTPException) and refused.status_code == 409
    assert repo.find_by_order_id("m1")["status"] == "paid" and freeze < 1


async def test_a_failed_grant_can_be_approved_again(env):
    from app.routes.payment import approve_manual_payment as approve

    repo, state = env
    state["up"] = False
    with pytest.raises(HTTPException) as failed:
        await approve("m1", None, ADMIN)
    assert failed.value.status_code == 503
    assert repo.find_by_order_id("m1")["status"] == "paid_grant_failed"

    state["up"] = True
    assert (await approve("m1", None, ADMIN))["granted"]
    row = repo.find_by_order_id("m1")
    assert row["status"] == "paid" and not row.get("grant_error")


async def test_lock_held_by_another_process_is_a_clean_409(env, monkeypatch):
    from app.routes.payment import approve_manual_payment as approve

    repo, state = env
    monkeypatch.setattr(repo, "LOCK_WAIT_SECONDS", 0.2)
    with repo.SettlementLock("m1"):
        with pytest.raises(HTTPException) as busy:
            await approve("m1", None, ADMIN)
    assert busy.value.status_code == 409 and state["grants"] == 0

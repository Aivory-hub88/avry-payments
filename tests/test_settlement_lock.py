"""Concurrent settlement must neither deadlock the event loop nor double-grant."""
import asyncio

import pytest

from app.services.payment_gateway import midtrans_service as svc


def test_order_lock_is_shared_per_order():
    assert svc._order_lock("a") is svc._order_lock("a")
    assert svc._order_lock("a") is not svc._order_lock("b")


@pytest.mark.asyncio
async def test_second_attempt_waits_without_blocking_the_loop(monkeypatch):
    """While attempt 1 is suspended on its grant call, attempt 2 must queue on
    the asyncio lock and leave the loop free, so attempt 1 can finish."""
    order = []
    release = asyncio.Event()

    async def fake_locked(order_id, expected_user_id=None):
        order.append("start")
        if len(order) == 1:
            await release.wait()  # stands in for the entitlement HTTP call
        order.append("end")
        return {"success": True}

    monkeypatch.setattr(svc, "_settle_order_locked", fake_locked)

    t1 = asyncio.create_task(svc.settle_order("o1"))
    await asyncio.sleep(0)
    t2 = asyncio.create_task(svc.settle_order("o1"))
    await asyncio.sleep(0.05)
    assert order == ["start"]  # second is queued, loop still responsive
    release.set()
    await asyncio.wait_for(asyncio.gather(t1, t2), timeout=2)
    assert order == ["start", "end", "start", "end"]


@pytest.mark.asyncio
async def test_busy_row_lock_is_a_retryable_result(monkeypatch):
    from app.database import payment_repo

    async def busy(order_id, expected_user_id=None):
        raise payment_repo.SettlementBusy(order_id)

    monkeypatch.setattr(svc, "_settle_order_locked", busy)
    result = await svc.settle_order("o2")
    assert result["success"] is False and not result.get("permanent")

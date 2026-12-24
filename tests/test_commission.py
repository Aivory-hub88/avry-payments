"""The distributor commission rules, without a database."""
from datetime import datetime, timezone
from decimal import Decimal

from app.services.commission import Order, compute, tier_for

RATE = 16000


def order(user, product, usd, day, company="nusa", affiliate="a1", n=[0]):
    n[0] += 1
    return Order(f"o{n[0]}", user, product, Decimal(str(usd)), int(usd * RATE),
                 datetime.fromisoformat(day).replace(tzinfo=timezone.utc),
                 company, affiliate if company else None)


def plain(user, product, usd, day):
    """An order with no distributor code."""
    return order(user, product, usd, day, company=None)


def usd(result, month, company="nusa"):
    return float(result[company][month]["commission_usd"])


def test_tier_borders():
    assert [tier_for(n).name for n in (0, 2, 3, 6, 7, 14, 15, 99)] == [
        "Starter", "Starter", "Active", "Active", "Priority", "Priority", "Elite", "Elite"]


def test_reaching_a_tier_raises_the_whole_month():
    two = [order(f"u{i}", "full_stack", 100, f"2026-08-0{i + 1}") for i in range(2)]
    assert usd(compute(two), "2026-08") == 20.0  # 10%
    three = two + [order("u9", "full_stack", 100, "2026-08-28")]
    assert usd(compute(three), "2026-08") == 45.0  # 15% of all three
    # The next month starts over.
    r = compute(three + [order("u10", "full_stack", 100, "2026-09-02")])
    assert usd(r, "2026-09") == 10.0


def test_monthly_plan_stops_at_the_cap_and_renewals_need_no_code():
    orders = [order("u1", "operational", 20, "2026-01-10")]
    orders += [plain("u1", "operational", 20, f"2026-0{m}-10") for m in range(2, 7)]
    r = compute(orders)
    assert sorted(r["nusa"]) == ["2026-01", "2026-02", "2026-03"]  # Starter: 3 months
    assert all(usd(r, m) == 1.6 for m in r["nusa"])
    assert r["nusa"]["2026-02"]["affiliates"]["a1"]["commission_usd"] == Decimal("1.60")


def test_changing_plan_does_not_restart_the_cap():
    r = compute([
        order("u1", "operational", 20, "2026-01-10"),
        plain("u1", "operational", 20, "2026-02-10"),
        plain("u1", "business", 50, "2026-03-10"),
        plain("u1", "business", 50, "2026-04-10"),
    ])
    assert sorted(r["nusa"]) == ["2026-01", "2026-02", "2026-03"]


def test_annual_plan_earns_once_on_what_was_paid():
    r = compute([order("u1", "business_annual", 540, "2026-01-10"),
                 plain("u1", "business_annual", 540, "2027-01-10")])
    assert list(r["nusa"]) == ["2026-01"]
    assert usd(r, "2026-01") == 43.2  # 8% of 540


def test_existing_customers_earn_nothing():
    assert compute([plain("u1", "operational", 20, "2026-01-01"),
                    order("u1", "full_stack", 100, "2026-02-01")]) == {}


def test_customer_stays_with_the_first_distributor():
    r = compute([order("u1", "full_stack", 100, "2026-01-01"),
                 order("u1", "full_stack", 100, "2026-02-01", company="jaya", affiliate="b1"),
                 plain("u1", "full_stack", 100, "2026-03-01")])
    assert list(r) == ["nusa"] and list(r["nusa"]) == ["2026-01"]


def test_free_first_order_still_brings_the_customer():
    r = compute([order("u1", "operational", 0, "2026-01-10"),
                 plain("u1", "operational", 20, "2026-02-10")])
    assert list(r["nusa"]) == ["2026-02"]
    assert r["nusa"]["2026-02"]["new_customers"] == 1
    assert usd(r, "2026-02") == 1.6


def test_months_follow_jakarta_time():
    # 18:00 UTC on 31 August is already September in Jakarta.
    r = compute([order("u1", "full_stack", 100, "2026-08-31T18:00:00")])
    assert list(r["nusa"]) == ["2026-09"]


def test_enterprise_is_left_out():
    assert compute([order("u1", "enterprise", 499, "2026-01-01")]) == {}

"""Aivory Suite team plans: price, name, commission and access."""
import asyncio

import pytest
from tests.test_commission import order, plain, usd

from app.services import payment_validation as pv
from app.services import pricing
from app.services.commission import compute


@pytest.mark.parametrize("product,price,people", [("suite_5", 10, 5), ("suite_10", 19, 10), ("suite_15", 29, 15)])
def test_catalogue(product, price, people):
    assert pricing.resolve_price_usd(product) == price
    assert pricing.product_name(product) == f"Aivory Suite (Monthly, up to {people} people)"
    assert pricing.public_catalogue()[product]["price_usd"] == price
    assert pricing.is_suite_product(product) and not pricing.is_mail_product(product)


def test_only_the_agreed_sizes_are_sold():
    for product in ("suite", "suite_1", "suite_20", "suite_5_annual"):
        assert not pricing.is_sellable(product)


def test_commission_counts_months_across_a_change_of_size():
    orders = [order("u1", "suite_5", 10, "2026-01-10")]
    orders += [plain("u1", "suite_15", 29, f"2026-0{m}-10") for m in range(2, 6)]
    r = compute(orders)
    assert sorted(r["nusa"]) == ["2026-01", "2026-02", "2026-03"]  # Starter: 3 months
    assert usd(r, "2026-01") == 0.8 and usd(r, "2026-02") == 2.32


def test_access_needs_a_paid_order(monkeypatch):
    rows = [{"user_id": "u1", "product": "suite_5", "status": "paid"}]
    monkeypatch.setattr(pv.db, "load_all_json", lambda name: rows)
    check = lambda user: asyncio.run(pv.PaymentValidationService().validate_access(user, "suite_5"))
    assert check("u1").allowed
    assert not check("u2").allowed and "$10 " in check("u2").message

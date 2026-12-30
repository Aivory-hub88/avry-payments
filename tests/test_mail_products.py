"""Aivory Mail SKUs: authoritative prices, Midtrans floor, validation."""
import asyncio

import pytest

from app.services import fx, pricing, promo
from app.services.payment_validation import PaymentValidationService

MAIL_PRICES = {
    "mail_annual_5": 15.0,
    "mail_annual_10": 25.0,
    "mail_annual": 35.0,
    "mail_extra_1": 1.0,
    "mail_extra_5": 5.0,
    "mail_extra_10": 9.0,
    "mail_assistant": 5.0,
}


@pytest.mark.parametrize("product,usd", MAIL_PRICES.items())
def test_server_side_prices(product, usd):
    assert pricing.resolve_price_usd(product) == usd
    assert pricing.is_sellable(product)
    assert pricing.is_mail_product(product)
    assert pricing.product_name(product) != product
    cat = pricing.public_catalogue()[product]
    assert cat["price_usd"] == usd


def test_non_mail_products_are_not_mail():
    assert not pricing.is_mail_product("operational")
    assert not pricing.is_mail_product("mail_extra_2")


def test_existing_prices_unchanged_by_float_catalogue():
    # Whatever the plan prices are, adding floats must not have changed them.
    assert pricing.resolve_price_usd("operational") == float(pricing.FIXED_PRICES_USD["operational"])
    assert pricing.resolve_price_usd("business_annual") == (
        pricing.resolve_price_usd("business") * pricing.ANNUAL_BILLING_MONTHS * 0.9
    )


def test_extra_mailbox_table_matches_catalogue():
    # Every extra SKU must be priced and carry a mailbox count; backend relies on it.
    for product, n in pricing.MAIL_EXTRA_MAILBOXES.items():
        assert product in pricing.FIXED_PRICES_USD and n > 0
    assert pricing.MAIL_BASE_MAILBOXES == 15


def test_one_dollar_clears_midtrans_floor_at_current_rate(monkeypatch):
    # Real-world-ish rate (1 USD = 18,271 IDR, incl. margin, per the cached rate).
    monkeypatch.setattr(fx, "current_rate", lambda: 18271)
    assert pricing.resolve_gross_amount_idr("mail_extra_1") == 18271
    usd, idr = pricing.resolve_charge("mail_extra_1")
    assert (usd, idr) == (1.0, 18271)


def test_floor_is_enforced_if_rate_collapses(monkeypatch):
    monkeypatch.setattr(fx, "current_rate", lambda: 900)
    with pytest.raises(pricing.UnknownProduct):
        pricing.resolve_gross_amount_idr("mail_extra_1")


def test_floor_holds_even_at_fx_sanity_band_minimum(monkeypatch):
    # The lowest rate fx will ever accept still leaves $1 above Rp 1.000.
    monkeypatch.setattr(fx, "current_rate", lambda: fx.MIN_PLAUSIBLE_RATE)
    assert pricing.resolve_gross_amount_idr("mail_extra_1") >= pricing.MIN_GROSS_AMOUNT_IDR


def test_promo_on_cheapest_sku_still_respects_floor(monkeypatch):
    monkeypatch.setattr(fx, "current_rate", lambda: 18271)
    # 75% off $1 = $0.25 = Rp 4,568: still chargeable.
    assert pricing.resolve_charge("mail_extra_1", discount_usd=0.75) == (0.25, 4568)
    # 99.9% off leaves $0.001 -> rounds to $0.00 -> refused unless free allowed.
    with pytest.raises(pricing.UnknownProduct):
        pricing.resolve_charge("mail_extra_1", discount_usd=0.999)
    assert pricing.resolve_charge("mail_extra_1", discount_usd=1.0, allow_free=True) == (0.0, 0)


def test_percent_promo_keeps_cents():
    assert promo.compute_discount_usd(0.5, "percent", 50) == 0.25


def _run(coro):
    return asyncio.run(coro)


def test_validate_access_requires_a_paid_row(monkeypatch):
    rows = [{"user_id": "u1", "product": "mail_annual", "status": "paid"},
            {"user_id": "u1", "product": "mail_assistant", "status": "pending"}]
    from app.services import payment_validation as pv
    monkeypatch.setattr(pv.db, "load_all_json", lambda name: rows)
    svc = PaymentValidationService()
    assert _run(svc.validate_access("u1", "mail_annual")).allowed
    assert not _run(svc.validate_access("u1", "mail_assistant")).allowed
    assert not _run(svc.validate_access("u2", "mail_annual")).allowed


def test_payment_required_message_shows_price(monkeypatch):
    from app.services import payment_validation as pv
    monkeypatch.setattr(pv.db, "load_all_json", lambda name: [])
    res = _run(PaymentValidationService().validate_access("u1", "mail_extra_1"))
    assert not res.allowed and res.payment_required
    assert "$1" in res.message and "$0 " not in res.message


def test_get_price_does_not_truncate_fractions():
    svc = PaymentValidationService()
    assert svc._get_price("mail_extra_1") == 1
    assert svc._get_price("operational") == int(pricing.FIXED_PRICES_USD["operational"])
    assert svc._get_price("nope") == 0

"""The method printed on a receipt: card, Google Pay, QRIS or a bank."""

import pytest

from app.routes.payment import _single_channel
from app.services import payment_method as pm


@pytest.mark.parametrize(
    "record, expected",
    [
        ({"payment_type": "credit_card", "payment_channel": "credit_card"}, "Credit Card"),
        ({"payment_type": "credit_card", "payment_channel": "google_pay"}, "Google Pay"),
        ({"payment_type": "credit_card"}, "Credit Card"),
        ({"payment_type": "qris", "payment_channel": "google_pay"}, "QRIS"),
        ({"payment_type": "qris"}, "QRIS"),
        ({"payment_type": "echannel"}, "Mandiri Bill Payment"),
        ({"payment_method": "promo_free"}, "Promo Code"),
        ({"payment_method": "manual_bank"}, "Manual Transfer"),
        ({}, "Midtrans"),
    ],
)
def test_label(record, expected):
    assert pm.label(record) == expected


@pytest.mark.parametrize(
    "status, expected",
    [
        ({"payment_type": "credit_card", "masked_card": "481111-1114"}, "Visa •••• 1114"),
        ({"payment_type": "credit_card", "masked_card": "521111-1117"}, "Mastercard •••• 1117"),
        ({"payment_type": "credit_card"}, None),
        ({"payment_type": "qris", "issuer": "dana", "acquirer": "gopay"}, "DANA"),
        ({"payment_type": "qris", "acquirer": "gopay"}, "GoPay"),
        ({"payment_type": "bank_transfer", "va_numbers": [{"bank": "bni", "va_number": "1"}]}, "BNI"),
        ({"payment_type": "bank_transfer", "permata_va_number": "8"}, "Permata"),
        ({"payment_type": "gopay"}, None),
    ],
)
def test_detail(status, expected):
    assert pm.detail_from_status(status) == expected


@pytest.mark.parametrize(
    "channels, expected",
    [
        (["google_pay"], "google_pay"),
        (["gpay"], "google_pay"),
        (["debit_card"], "credit_card"),
        (["bank_transfer"], "bank_transfer"),
        (["credit_card", "qris"], None),
        (None, None),
    ],
)
def test_single_channel(channels, expected):
    assert _single_channel(channels) == expected

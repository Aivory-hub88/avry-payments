"""
What the customer actually paid with, in words a receipt can print.

Midtrans reports `payment_type`, which is not enough on its own: Google Pay is
settled as an ordinary `credit_card` charge, and one `bank_transfer` could be
any of five banks. So the channel picked at checkout is recorded on the order,
and the card brand, wallet or bank is taken from the status response.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

_LABELS = {
    "credit_card": "Credit Card",
    "google_pay": "Google Pay",
    "qris": "QRIS",
    "gopay": "GoPay",
    "shopeepay": "ShopeePay",
    "dana": "DANA",
    "bank_transfer": "Virtual Account",
    "echannel": "Mandiri Bill Payment",
    "promo_free": "Promo Code",
}

_NAMES = {
    "bni": "BNI", "bri": "BRI", "bsi": "BSI", "bca": "BCA", "cimb": "CIMB Niaga",
    "permata": "Permata", "mandiri": "Mandiri", "gopay": "GoPay", "dana": "DANA",
    "ovo": "OVO", "shopeepay": "ShopeePay", "linkaja": "LinkAja",
    "airpay shopee": "ShopeePay",
}


def _name(raw: Any) -> str:
    text = str(raw or "").strip()
    return _NAMES.get(text.lower(), text.title())


def _card_brand(first_digits: str) -> str:
    if first_digits.startswith("4"):
        return "Visa"
    if first_digits[:2] in {"51", "52", "53", "54", "55"} or "2221" <= first_digits[:4] <= "2720":
        return "Mastercard"
    if first_digits.startswith("35"):
        return "JCB"
    if first_digits[:2] in {"34", "37"}:
        return "Amex"
    return "Card"


def detail_from_status(status: Dict[str, Any]) -> Optional[str]:
    """
    The card, wallet or bank behind a Midtrans status response.

    Only the brand and last four digits of a card are kept.
    """
    payment_type = status.get("payment_type")
    if payment_type == "credit_card":
        masked = str(status.get("masked_card") or "")
        if len(masked) < 4 or not masked[-4:].isdigit():
            return None
        return f"{_card_brand(masked.split('-')[0])} •••• {masked[-4:]}"
    if payment_type == "qris":
        wallet = status.get("issuer") or status.get("acquirer")
        return _name(wallet) if wallet else None
    if payment_type == "bank_transfer":
        banks = status.get("va_numbers") or []
        if banks and banks[0].get("bank"):
            return _name(banks[0]["bank"])
        return "Permata" if status.get("permata_va_number") else None
    return None


def label(record: Dict[str, Any]) -> str:
    """The method name printed on the receipt."""
    if record.get("payment_method") == "promo_free":
        return _LABELS["promo_free"]
    if str(record.get("payment_method") or "").startswith("manual_"):
        return "Manual Transfer"
    payment_type = record.get("payment_type")
    channel = record.get("payment_channel")
    # Google Pay arrives as a card charge. Any other mismatch means the customer
    # switched method on the gateway's page, so the gateway's word wins.
    if channel == "google_pay" and payment_type in (None, "credit_card"):
        return _LABELS["google_pay"]
    key = payment_type or channel
    return _LABELS.get(key, "Midtrans") if key else "Midtrans"

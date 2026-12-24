"""
Midtrans Payment Gateway Service
Handles payment processing, transaction management, and webhook handling.

Trust model
-----------
Nothing a client sends about money is trusted:

* prices come from `app.services.pricing`, never from the request body;
* a webhook is only acted on if its `signature_key` matches
  SHA512(order_id + status_code + gross_amount + server_key), which only a
  party holding the server key can produce;
* even a correctly signed notification is re-checked against Midtrans'
  `/v2/{order_id}/status` endpoint, so a replayed-but-valid old notification
  cannot resurrect a cancelled order;
* entitlements are granted exactly once per order (`granted_at` on the payment
  record), because Midtrans retries notifications until it gets a 200.
"""

import asyncio
import base64
import hashlib
import logging
import weakref
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import httpx

from app.config import settings
from app.services import payment_method, pricing

logger = logging.getLogger(__name__)

# Transaction states that mean "the money is ours".
SETTLED_STATUSES = {"settlement", "capture"}
# States that mean the order will never be paid.
FAILED_STATUSES = {"deny", "cancel", "expire", "failure"}
# States that mean money went back after settlement.
REFUND_STATUSES = {"refund", "partial_refund", "chargeback", "partial_chargeback"}


class MidtransConfig:
    """Midtrans endpoint configuration derived from settings."""

    def __init__(self) -> None:
        self.server_key = settings.midtrans_server_key
        self.client_key = settings.midtrans_client_key
        self.is_production = settings.midtrans_is_production
        self.api_url = (
            "https://api.midtrans.com"
            if self.is_production
            else "https://api.sandbox.midtrans.com"
        )
        self.snap_url = (
            "https://app.midtrans.com"
            if self.is_production
            else "https://app.sandbox.midtrans.com"
        )

    @staticmethod
    def convert_usd_to_idr(usd_amount: float) -> int:
        """Convert USD to IDR at the configured rate."""
        return pricing.usd_to_idr(usd_amount)


midtrans_config = MidtransConfig()


class MidtransPaymentService:
    """
    Midtrans Payment Gateway Service

    Handles transaction creation, status verification, signed webhook
    processing, and refunds.
    """

    def __init__(self) -> None:
        self.server_key = midtrans_config.server_key
        self.client_key = midtrans_config.client_key
        self.is_production = midtrans_config.is_production
        self.api_url = midtrans_config.api_url
        self.snap_url = midtrans_config.snap_url

        # Mock mode is a *development* convenience. It must never engage in
        # production: silently minting fake successful payments there would
        # hand out paid products for free.
        self.mock_mode = not self.server_key and not self.is_production

        if self.is_production and not self.server_key:
            raise RuntimeError(
                "MIDTRANS_SERVER_KEY is required when MIDTRANS_IS_PRODUCTION=true"
            )
        if not self.server_key:
            logger.warning(
                "MIDTRANS_SERVER_KEY not configured - using MOCK mode (development only)"
            )
        if not self.client_key:
            logger.warning("MIDTRANS_CLIENT_KEY not configured - frontend checkout unavailable")

        mode = "MOCK (development)" if self.mock_mode else (
            "PRODUCTION" if self.is_production else "SANDBOX"
        )
        logger.info(
            "Midtrans initialised: %s | api=%s | usd_idr_rate=%s",
            mode, self.api_url, settings.usd_idr_rate,
        )

    # ------------------------------------------------------------------
    # Auth helpers
    # ------------------------------------------------------------------

    def _encode_basic_auth(self) -> str:
        """Encode the server key for Basic auth ("ServerKey:" per Midtrans docs)."""
        if not self.server_key:
            return ""
        return base64.b64encode(f"{self.server_key}:".encode()).decode()

    def _get_headers(self) -> Dict[str, str]:
        """Authentication headers for the Midtrans REST API."""
        return {
            "Authorization": f"Basic {self._encode_basic_auth()}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    # ------------------------------------------------------------------
    # Signature verification
    # ------------------------------------------------------------------

    def verify_notification_signature(self, payload: Dict[str, Any]) -> bool:
        """
        Verify a Midtrans notification's `signature_key`.

        Midtrans computes SHA512(order_id + status_code + gross_amount + server_key).
        Only a holder of the server key can produce it, which is what makes the
        webhook endpoint safe to expose unauthenticated.
        """
        if not self.server_key:
            # Without a server key there is nothing to verify against; refusing
            # is the only safe answer (mock mode never receives real webhooks).
            logger.error("Cannot verify webhook signature: no server key configured")
            return False

        received = payload.get("signature_key") or ""
        order_id = payload.get("order_id") or ""
        status_code = payload.get("status_code") or ""
        gross_amount = payload.get("gross_amount") or ""

        if not (received and order_id and status_code and gross_amount):
            logger.warning(
                "Webhook rejected: missing signature fields (order_id=%r)", order_id
            )
            return False

        expected = hashlib.sha512(
            f"{order_id}{status_code}{gross_amount}{self.server_key}".encode()
        ).hexdigest()

        # Constant-time compare: a timing oracle here would leak the digest.
        if not hmac_compare(expected, received):
            logger.warning("Webhook rejected: bad signature for order %s", order_id)
            return False
        return True

    # Snap channel identifiers this merchant account accepts, verified by
    # issuing a real token against each one. A request naming anything else is
    # not forwarded: Midtrans rejects the whole transaction on an unrecognised
    # channel, so a stale frontend would break checkout outright instead of
    # merely falling back to the full channel list.
    SUPPORTED_SNAP_CHANNELS = frozenset(
        {
            "credit_card", "gopay", "dana", "qris", "other_qris", "shopeepay",
            # Google Pay: Midtrans serves it through Snap only (no Core API
            # payment_type without embedding Google's own button) and needs
            # credit_card.secure = true, which every transaction already sets.
            "google_pay",
            # Virtual accounts and Mandiri bill payment. Checked 2026-10-19 by
            # creating a Snap token naming each and reading back what Snap
            # rendered: these are shown; bca_va, shopeepay and dana are not
            # (not activated on the account), and Snap silently drops them.
            "echannel", "bni_va", "bri_va", "permata_va", "cimb_va", "bsi_va", "other_va",
        }
    )

    # Every bank-transfer channel Snap shows for this account, in the order
    # customers should see them. The checkout's "Virtual Account" tile sends
    # `bank_transfer`, which expands to this list so Snap opens on the bank
    # picker.
    VA_SNAP_CHANNELS = (
        "bni_va", "bri_va", "echannel", "permata_va", "cimb_va", "bsi_va", "other_va",
    )

    # Midtrans has no separate debit-card channel: Visa/Mastercard/JCB debit
    # cards are acquired through `credit_card` exactly like credit cards. Our
    # own checkout UI still lists "Debit Card" as its own tile, so accept that
    # label and fold it into the channel that actually processes it rather than
    # dropping it as unsupported (which would silently widen the Snap list).
    CHANNEL_ALIASES = {
        "gpay": "google_pay",
        "googlepay": "google_pay",
        "debit_card": "credit_card",
        "debitcard": "credit_card",
        "debit": "credit_card",
        "card": "credit_card",
    }
    # One caller-facing name standing for a group of Snap channels.
    CHANNEL_GROUPS = {
        "bank_transfer": VA_SNAP_CHANNELS,
        "virtual_account": VA_SNAP_CHANNELS,
        "va": VA_SNAP_CHANNELS,
    }

    # The channels checkout offers when the caller expresses no preference.
    # Without this Snap falls back to *every* channel enabled on the merchant
    # account — bank transfer/VA, Indomaret, Alfamart, Akulaku, Kredivo — which
    # is not what we sell against. Ordered as Snap should present them.
    # DANA was dropped from checkout: Core API has no payment_type for it, so
    # it could never move off Snap, and offering a channel that can never get
    # the Aivory-drawn payment screen just splits the experience. Customers
    # paying with DANA scan the QRIS code instead, which the DANA app supports.
    #
    # Bank transfer / VA is offered again (2026-10-19): the merchant account
    # has the VAs activated, and until Core API is activated Snap is the only
    # way to take any payment, so it should show every method we can collect.
    DEFAULT_SNAP_CHANNELS = ("credit_card", "google_pay", "gopay", "qris", "shopeepay") + VA_SNAP_CHANNELS

    @classmethod
    def normalise_channels(cls, channels: Optional[List[str]]) -> List[str]:
        """
        Map caller-supplied channel names onto real Snap channels.

        Aliases are resolved first, unknown names dropped, and duplicates
        collapsed while preserving the caller's ordering (Snap renders the list
        in the order it is given, so the first entry is the tile the customer
        lands on).
        """
        resolved: List[str] = []
        for raw in channels or []:
            if not isinstance(raw, str):
                continue
            # Fold the display spellings a UI is likely to send ("Debit Card",
            # "credit-card") onto the snake_case Snap identifiers.
            key = "_".join(raw.strip().lower().replace("-", " ").split())
            key = cls.CHANNEL_ALIASES.get(key, key)
            for channel in cls.CHANNEL_GROUPS.get(key, (key,)):
                if channel in cls.SUPPORTED_SNAP_CHANNELS and channel not in resolved:
                    resolved.append(channel)
        return resolved

    # ------------------------------------------------------------------
    # Transaction creation
    # ------------------------------------------------------------------

    async def create_transaction(
        self,
        user_id: str,
        product: str,
        customer_details: Optional[Dict[str, Any]] = None,
        custom_field1: Optional[str] = None,
        custom_field2: Optional[str] = None,
        enabled_payments: Optional[List[str]] = None,
        discount_usd: float = 0.0,
    ) -> Dict[str, Any]:
        """
        Create a Snap transaction for `product`.

        `discount_usd` is a promo discount the caller derived server-side via
        `promo.quote()`; it is the only way a charge goes below list price.

        The amount is resolved server-side from the product catalogue; there is
        deliberately no `amount` parameter for a caller to influence.
        """
        from app.utils.id_generator import generate_id

        order_id = generate_id(f"payment_{pricing.canonical_product(product)}")
        amount_usd, amount_idr = pricing.resolve_charge(product, discount_usd)

        expiry_start = datetime.now(timezone.utc)
        transaction_data: Dict[str, Any] = {
            "transaction_details": {
                "order_id": order_id,
                "gross_amount": amount_idr,
            },
            "item_details": [
                {
                    "id": pricing.canonical_product(product),
                    "price": amount_idr,
                    "quantity": 1,
                    "name": pricing.product_name(product)[:50],
                }
            ],
            "customer_details": customer_details or {},
            "callbacks": {"finish": settings.payment_finish_redirect_url},
            "expiry": {
                "start_time": expiry_start.strftime("%Y-%m-%d %H:%M:%S +0000"),
                "unit": "hour",
                "duration": settings.payment_expiry_hours,
            },
            "credit_card": {"secure": True},
        }

        # Honour the channel the customer already chose on our own page, so
        # Snap opens on it instead of asking them to pick a second time.
        # Unknown values are dropped rather than forwarded.
        #
        # `enabled_payments` is now always sent. Omitting it lets Snap fall back
        # to every channel enabled on the merchant account, which is how bank
        # transfer/VA, Indomaret and the paylaters ended up in checkout; the
        # default list keeps that to the channels we actually support.
        requested = self.normalise_channels(enabled_payments)
        if enabled_payments and not requested:
            logger.warning(
                "Ignoring unsupported enabled_payments %s; falling back to %s",
                enabled_payments,
                list(self.DEFAULT_SNAP_CHANNELS),
            )
        transaction_data["enabled_payments"] = requested or list(self.DEFAULT_SNAP_CHANNELS)

        if custom_field1:
            transaction_data["custom_field1"] = custom_field1
        if custom_field2:
            transaction_data["custom_field2"] = custom_field2

        if self.mock_mode:
            logger.info("[MOCK] Transaction created: %s (%s IDR)", order_id, amount_idr)
            return {
                "success": True,
                "is_mock": True,
                "order_id": order_id,
                "token": f"mock_token_{order_id}",
                "redirect_url": f"{self.snap_url}/snap/v1/redirection/{order_id}",
                "transaction_id": f"mock_txn_{order_id}",
                "amount_usd": amount_usd,
                "amount_idr": amount_idr,
            }

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.post(
                    f"{self.snap_url}/snap/v1/transactions",
                    json=transaction_data,
                    headers=self._get_headers(),
                )
                response.raise_for_status()
                result = response.json()

            logger.info("Transaction created: %s (%s IDR)", order_id, amount_idr)
            return {
                "success": True,
                "is_mock": False,
                "order_id": order_id,
                "token": result.get("token"),
                "redirect_url": result.get("redirect_url"),
                "transaction_id": result.get("transaction_id"),
                "amount_usd": amount_usd,
                "amount_idr": amount_idr,
            }

        except httpx.HTTPStatusError as e:
            logger.error(
                "Midtrans API error creating %s: %s - %s",
                order_id, e.response.status_code, e.response.text,
            )
            return {
                "success": False,
                "is_mock": False,
                "error": f"Payment gateway rejected the transaction ({e.response.status_code})",
            }
        except Exception as e:
            logger.error("Error creating transaction %s: %s", order_id, e)
            return {"success": False, "is_mock": False, "error": "Could not reach payment gateway"}

    # ------------------------------------------------------------------
    # Core API charge (Aivory-owned checkout UI)
    # ------------------------------------------------------------------

    # Core API `payment_type` per channel id the frontend already uses, with
    # the extra payload each one demands. Every entry was verified against
    # PRODUCTION by charging with gross_amount 0 — which cannot create a
    # transaction — and reading which validator answered.
    #
    # `dana` is deliberately absent: Core API answers "payment_type is not
    # supported: dana". DANA exists under Snap only, so that channel has to
    # stay on the Snap path (or be served by QRIS, which the DANA app scans).
    CORE_API_CHANNELS: Dict[str, Dict[str, Any]] = {
        "gopay": {"payment_type": "gopay"},
        "qris": {"payment_type": "qris", "extra": {"qris": {"acquirer": "gopay"}}},
        "shopeepay": {"payment_type": "shopeepay", "needs_callback_url": True},
        "credit_card": {"payment_type": "credit_card", "needs_card_token": True},
        # Google Pay is a card charge whose token comes from Google's own
        # button (gateway "midtrans") instead of Midtrans' card-token JS.
        "google_pay": {
            "payment_type": "credit_card",
            "needs_google_pay_token": True,
            "host": "pay",
        },
        "bank_transfer": {"payment_type": "bank_transfer", "needs_bank": True},
        # Mandiri has no VA here: it is a bill payment (biller code + bill key).
        "echannel": {"payment_type": "echannel", "needs_bill_info": True},
    }

    # VA banks activated for Core API on the merchant account (probed
    # 2026-10-26: bni, bri, permata, cimb, bsi and Mandiri bill answer 201;
    # bca answers 402 "Payment channel is not activated").
    CORE_API_VA_BANKS = ("bni", "bri", "permata", "cimb", "bsi")

    @staticmethod
    def _render_payload(result: Dict[str, Any]) -> Dict[str, Any]:
        """
        Pull out the few fields the checkout page needs in order to draw the
        payment itself, so no caller has to know Core API's response shape.

        Only one of these is populated for a given channel; the rest stay None.
        """
        actions = {a.get("name"): a.get("url") for a in (result.get("actions") or [])}
        va = (result.get("va_numbers") or [{}])[0]

        return {
            # QRIS / GoPay QR
            "qr_string": result.get("qr_string"),
            "qr_url": actions.get("generate-qr-code"),
            # GoPay / ShopeePay app hand-off
            "deeplink_url": actions.get("deeplink-redirect"),
            # Virtual account
            "va_number": va.get("va_number") or result.get("bill_key"),
            "va_bank": va.get("bank") or ("mandiri" if result.get("bill_key") else None),
            "biller_code": result.get("biller_code"),
            # Card 3DS — the issuing bank's own page
            "redirect_url": result.get("redirect_url"),
        }

    async def create_charge(
        self,
        user_id: str,
        product: str,
        channel: str,
        customer_details: Optional[Dict[str, Any]] = None,
        card_token_id: Optional[str] = None,
        bank: Optional[str] = None,
        callback_url: Optional[str] = None,
        discount_usd: float = 0.0,
        google_pay_token: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Charge via Core API so the checkout UI stays ours.

        This does NOT replace `create_transaction`: both paths are live so the
        migration can be rolled out — and rolled back — one channel at a time.
        Snap remains the only route for `dana`.

        The amount is resolved server-side from the product catalogue, exactly
        as in the Snap path; there is deliberately no `amount` parameter.
        """
        from app.utils.id_generator import generate_id

        # "Virtual account at Mandiri" is a Mandiri bill payment.
        if channel == "bank_transfer" and (bank or "").lower() == "mandiri":
            channel = "echannel"
        if channel == "bank_transfer":
            bank = (bank or "").lower()
            if bank not in self.CORE_API_VA_BANKS:
                return {
                    "success": False,
                    "error": "Choose a bank for the virtual account",
                    "fallback_to_snap": False,
                }

        spec = self.CORE_API_CHANNELS.get(channel)
        if spec is None:
            # Not an error the customer caused — a caller asked for a channel
            # Core API cannot serve, and Snap should have handled it.
            logger.warning("Core API charge refused: unsupported channel %r", channel)
            return {
                "success": False,
                "error": f"Channel '{channel}' is not available on the direct payment path",
                "fallback_to_snap": True,
            }

        if spec.get("needs_card_token") and not card_token_id:
            # Raw card details must never reach this service: the browser
            # exchanges them with Midtrans for a token first.
            return {"success": False, "error": "Card token is required"}

        if spec.get("needs_google_pay_token") and not (
            isinstance(google_pay_token, dict) and google_pay_token.get("signedMessage")
        ):
            return {"success": False, "error": "Google Pay token is required"}

        order_id = generate_id(f"payment_{pricing.canonical_product(product)}")
        amount_usd, amount_idr = pricing.resolve_charge(product, discount_usd)

        payload: Dict[str, Any] = {
            "payment_type": spec["payment_type"],
            "transaction_details": {"order_id": order_id, "gross_amount": amount_idr},
            "item_details": [
                {
                    "id": pricing.canonical_product(product),
                    "price": amount_idr,
                    "quantity": 1,
                    "name": pricing.product_name(product)[:50],
                }
            ],
            "customer_details": customer_details or {},
        }
        payload.update(spec.get("extra") or {})

        if spec.get("needs_card_token"):
            payload["credit_card"] = {"token_id": card_token_id, "authentication": True}
        if spec.get("needs_google_pay_token"):
            payload["credit_card"] = {
                "google_pay_token": google_pay_token,
                "authentication": True,
            }
        if spec.get("needs_bank"):
            payload["bank_transfer"] = {"bank": bank}
        if spec.get("needs_bill_info"):
            # Shown on the customer's Mandiri app: label (<=10) + item (<=30).
            payload["echannel"] = {
                "bill_info1": "Payment",
                "bill_info2": pricing.product_name(product)[:30],
            }
        if spec.get("needs_callback_url"):
            payload["shopeepay"] = {
                "callback_url": callback_url or settings.payment_finish_redirect_url
            }

        if self.mock_mode:
            logger.info("[MOCK] Core API charge: %s %s (%s IDR)", channel, order_id, amount_idr)
            return {
                "success": True,
                "is_mock": True,
                "order_id": order_id,
                "channel": channel,
                "transaction_status": "pending",
                "amount_usd": amount_usd,
                "amount_idr": amount_idr,
                **self._render_payload({}),
            }

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.post(
                    f"{self.pay_api_url if spec.get('host') == 'pay' else self.api_url}/v2/charge",
                    json=payload,
                    headers=self._get_headers(),
                )
                result = response.json()
                response.raise_for_status()
        except httpx.HTTPStatusError as e:
            # Midtrans puts the real reason in validation_messages; it is far
            # more useful in the log than the status code alone.
            logger.error(
                "Core API charge rejected for %s (%s): %s - %s",
                order_id, channel, e.response.status_code, e.response.text[:400],
            )
            return {
                "success": False,
                "error": f"Payment gateway rejected the transaction ({e.response.status_code})",
            }
        except Exception as e:
            logger.error("Core API charge failed for %s (%s): %s", order_id, channel, e)
            return {"success": False, "error": "Could not reach payment gateway"}

        # Core API answers HTTP 200 even when it refuses a charge: the verdict is
        # the body's own status_code ("201" created, "200" captured/settled). A
        # refusal used to be reported as success, so a customer picking GoPay
        # or QRIS on an account where those Core API channels are not activated
        # was shown an empty "awaiting payment" screen with no QR at all.
        body_code = str(result.get("status_code") or "")
        if body_code not in ("200", "201"):
            message = result.get("status_message") or "Payment gateway refused the charge"
            logger.error(
                "Core API charge refused for %s (%s): %s %s %s",
                order_id, channel, body_code, message,
                (result.get("validation_messages") or "")[:300] if isinstance(result.get("validation_messages"), str)
                else result.get("validation_messages"),
            )
            return {
                "success": False,
                "error": message,
                "status_code": body_code,
                # "Payment channel is not activated" (402) and anything else the
                # merchant account can't do on Core API: Snap may still serve it.
                "fallback_to_snap": channel != "credit_card" or body_code == "402",
            }

        status = result.get("transaction_status")
        logger.info(
            "Core API charge created: %s (%s, %s IDR) -> %s",
            order_id, channel, amount_idr, status,
        )
        return {
            "success": True,
            "is_mock": False,
            "order_id": order_id,
            "channel": channel,
            "transaction_id": result.get("transaction_id"),
            # The webhook remains the authority on settlement; this is only
            # what the gateway said at the moment of charging.
            "transaction_status": status,
            "fraud_status": result.get("fraud_status"),
            "expiry_time": result.get("expiry_time"),
            "amount_usd": amount_usd,
            "amount_idr": amount_idr,
            **self._render_payload(result),
        }

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------

    async def get_transaction_status(self, order_id: str) -> Dict[str, Any]:
        """Fetch the authoritative transaction status from Midtrans."""
        if not self.server_key:
            raise ValueError("Midtrans server key not configured")

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.get(
                    f"{self.api_url}/v2/{order_id}/status",
                    headers=self._get_headers(),
                )
                response.raise_for_status()
                result = response.json()

            logger.info(
                "Transaction status: %s - %s", order_id, result.get("transaction_status")
            )
            return {
                "success": True,
                "order_id": order_id,
                "transaction_id": result.get("transaction_id"),
                "transaction_status": result.get("transaction_status"),
                "payment_type": result.get("payment_type"),
                "fraud_status": result.get("fraud_status"),
                "gross_amount": result.get("gross_amount"),
                "refund_amount": result.get("refund_amount"),
                "status_code": result.get("status_code"),
                "payment_detail": payment_method.detail_from_status(result),
            }

        except httpx.HTTPStatusError as e:
            logger.error(
                "Error getting status for %s: %s", order_id, e.response.status_code
            )
            return {
                "success": False,
                "error": f"Could not verify transaction ({e.response.status_code})",
            }
        except Exception as e:
            logger.error("Error checking status for %s: %s", order_id, e)
            return {"success": False, "error": "Could not reach payment gateway"}

    # ------------------------------------------------------------------
    # Settlement
    # ------------------------------------------------------------------

    @staticmethod
    def _is_settled(transaction_status: str, fraud_status: str) -> bool:
        """Whether a status pair means the payment is complete and safe to honour."""
        if transaction_status not in SETTLED_STATUSES:
            return False
        # `capture` on a card is only final once fraud screening accepts it;
        # "challenge" means a human still has to review it.
        if fraud_status and fraud_status not in ("accept", ""):
            return False
        return True

    # One asyncio lock per order, shared by the webhook, the browser confirm call
    # and an admin deciding a manual payment. SettlementLock waits on Postgres synchronously, so if a second
    # attempt reached it while the first was suspended on the entitlement HTTP
    # call, the whole event loop would block and the first could never resume.
    # Queueing here instead lets the waiter yield to the loop.
    _order_locks: "weakref.WeakValueDictionary[str, asyncio.Lock]" = (
        weakref.WeakValueDictionary()
    )

    @classmethod
    def order_lock(cls, order_id: str) -> asyncio.Lock:
        lock = cls._order_locks.get(order_id)
        if lock is None:
            lock = asyncio.Lock()
            cls._order_locks[order_id] = lock
        return lock

    async def settle_order(
        self, order_id: str, expected_user_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """Settle `order_id`, one attempt at a time per order (see order_lock)."""
        from app.database import payment_repo

        async with self.order_lock(order_id):
            try:
                return await self._settle_order_locked(order_id, expected_user_id)
            except payment_repo.SettlementBusy:
                # Another container holds the row lock; transient, so the caller
                # (or Midtrans' own retry) simply tries again.
                logger.warning("Settlement for %s busy elsewhere; retry later", order_id)
                return {"success": False, "error": "Settlement in progress, retry"}

    async def _settle_order_locked(
        self, order_id: str, expected_user_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Verify `order_id` against Midtrans and, if paid, apply its entitlement once.

        The single settlement path shared by the webhook and the browser-driven
        confirm call, so both get identical verification and identical idempotency.

        Ordering is deliberate: the authoritative status is fetched *before* the
        row lock is taken, so a slow Midtrans call never holds a database
        transaction open. The "already granted?" test is then repeated inside the
        lock, which is what makes two concurrent attempts safe rather than merely
        unlikely to collide.
        """
        from app.database import payment_repo

        record = payment_repo.find_by_order_id(order_id)

        if not record:
            # Nothing to apply and retrying will never help, so this is a
            # permanent outcome: the caller should acknowledge, not retry.
            logger.warning("Settlement for unknown order %s", order_id)
            return {
                "success": False, "permanent": True,
                "error": "Unknown order", "order_id": order_id,
            }

        if expected_user_id and record.get("user_id") != expected_user_id:
            logger.warning(
                "Settlement for %s rejected: caller %s does not own it",
                order_id, expected_user_id,
            )
            return {
                "success": False, "permanent": True,
                "error": "Order does not belong to caller",
            }

        # Already honoured — Midtrans retries, so a duplicate notification is the
        # normal path here, not an error.
        if record.get("granted_at"):
            logger.info("Order %s already granted at %s", order_id, record["granted_at"])
            return {
                "success": True, "order_id": order_id,
                "status": record.get("status"), "already_granted": True,
            }

        is_mock = bool(record.get("is_mock"))
        if is_mock and self.is_production:
            logger.error("Refusing to settle mock order %s in production", order_id)
            return {
                "success": False, "permanent": True,
                "error": "Mock payments cannot settle in production",
            }

        # --- Establish the authoritative status, outside any lock -------------
        if is_mock:
            status = {
                "success": True,
                "transaction_status": "settlement",
                "fraud_status": "accept",
                "gross_amount": str(record.get("amount_idr") or 0),
                "payment_type": "mock",
                "transaction_id": record.get("transaction_id"),
            }
        else:
            status = await self.get_transaction_status(order_id)
            if not status.get("success"):
                # Transient: let the caller retry (Midtrans will re-notify).
                return {"success": False, "error": status.get("error", "Verification failed")}

        transaction_status = status.get("transaction_status") or ""
        fraud_status = status.get("fraud_status") or ""
        common = {
            "transaction_status": transaction_status,
            "fraud_status": fraud_status,
            "payment_type": status.get("payment_type"),
            "gateway_response": status,
        }
        if status.get("payment_detail"):
            common["payment_detail"] = status["payment_detail"]

        # --- Decide and apply, under the row lock ----------------------------
        with payment_repo.SettlementLock(order_id) as lock:
            locked = lock.record
            if not locked:
                return {
                    "success": False, "permanent": True,
                    "error": "Unknown order", "order_id": order_id,
                }

            # Re-check under the lock: a concurrent attempt may have granted
            # between our read above and acquiring the lock.
            if locked.get("granted_at"):
                logger.info("Order %s granted concurrently; nothing to do", order_id)
                return {
                    "success": True, "order_id": order_id,
                    "status": locked.get("status"), "already_granted": True,
                }

            if not self._is_settled(transaction_status, fraud_status):
                new_status = "failed" if transaction_status in FAILED_STATUSES else "pending"
                lock.update(status=new_status, **common)
                logger.info(
                    "Order %s not settled (status=%s fraud=%s)",
                    order_id, transaction_status, fraud_status,
                )
                return {
                    "success": True, "order_id": order_id, "status": new_status,
                    "transaction_status": transaction_status, "granted": False,
                }

            # The sum Midtrans actually collected must match what we priced.
            expected_idr = locked.get("amount_idr")
            if expected_idr and not is_mock:
                try:
                    paid_idr = int(float(status.get("gross_amount") or 0))
                except (TypeError, ValueError):
                    paid_idr = 0
                if paid_idr != int(expected_idr):
                    logger.error(
                        "Order %s amount mismatch: expected %s IDR, Midtrans reports %s IDR",
                        order_id, expected_idr, paid_idr,
                    )
                    lock.update(status="amount_mismatch", **common)
                    # Retrying cannot fix a wrong amount — flag for a human.
                    return {
                        "success": False, "permanent": True,
                        "error": "Payment amount mismatch", "order_id": order_id,
                    }

            # Apply the entitlement, then mark granted. Marking last means a
            # crash mid-grant leaves the order retryable rather than silently
            # consumed; the grant itself is idempotent on order_id in Postgres,
            # so a retry cannot double-apply.
            from app.services.entitlements import apply_entitlement

            granted, detail = await apply_entitlement(
                user_id=locked.get("user_id"),
                product=locked.get("product"),
                # Granted at list value: a promo reduces the charge, not the product.
                amount_usd=float(locked.get("list_amount_usd") or locked.get("amount") or 0),
                order_id=order_id,
            )

            if not granted:
                lock.update(status="paid_grant_failed", grant_error=detail, **common)
                logger.error("Order %s paid but entitlement failed: %s", order_id, detail)
                return {
                    "success": False,
                    "error": "Payment recorded but entitlement failed",
                    "order_id": order_id,
                }

            lock.update(
                status="paid",
                granted_at=datetime.now(timezone.utc),
                grant_detail={"detail": detail},
                **common,
            )
            # Only a settled order gets an invoice number.
            payment_repo.assign_invoice_number(lock)
            settled_record = dict(lock.record or locked)

        # Notify outside the lock: a slow SMTP call must not hold a row lock, and
        # a failed notification must never undo a successful payment.
        await self._notify_settled(settled_record, detail)

        logger.info("Order %s settled and entitlement applied", order_id)
        return {
            "success": True, "order_id": order_id, "status": "paid",
            "transaction_status": transaction_status, "granted": True,
            "detail": detail,
        }

    async def _notify_settled(self, record, detail: str) -> None:
        """Fire purchase notifications, swallowing any failure."""
        try:
            from app.services import notifications

            await notifications.payment_settled(record, detail)
        except Exception as e:
            logger.error(
                "Notification failed for order %s (payment stands): %s",
                record.get("order_id"), e,
            )

    async def handle_webhook(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Process a Midtrans HTTP notification.

        The caller must have already verified the signature; this only decides
        what to do with a trusted notification.
        """
        order_id = payload.get("order_id", "")
        logger.info(
            "Webhook accepted: %s - %s - %s",
            order_id,
            payload.get("transaction_status"),
            payload.get("fraud_status"),
        )
        if payload.get("transaction_status") in REFUND_STATUSES:
            return await self.record_refund(order_id)
        return await self.settle_order(order_id)

    # ------------------------------------------------------------------
    # Refunds
    # ------------------------------------------------------------------

    async def record_refund(self, order_id: str) -> Dict[str, Any]:
        """
        Note in the ledger how much of a settled order Midtrans says was given
        back. The order stays 'paid' and keeps its entitlement: this only stops
        returned money from counting as received.
        """
        from app.database import payment_repo

        status = await self.get_transaction_status(order_id)
        if not status.get("success"):
            return {"success": False, "error": status.get("error", "Verification failed")}
        state = status.get("transaction_status")
        if state not in REFUND_STATUSES:
            return {"success": True, "order_id": order_id, "status": state}

        async with self.order_lock(order_id):
            try:
                with payment_repo.SettlementLock(order_id) as lock:
                    if not lock.record:
                        return {
                            "success": False, "permanent": True,
                            "error": "Unknown order", "order_id": order_id,
                        }
                    total = int(lock.record.get("amount_idr") or 0)
                    given_back = total
                    if state.startswith("partial_"):
                        try:
                            given_back = min(total, int(float(status["refund_amount"])))
                        except (KeyError, TypeError, ValueError):
                            logger.error("No refund amount for %s; counting it as full", order_id)
                    lock.update(transaction_status=state, refunded_idr=given_back)
            except payment_repo.SettlementBusy:
                return {"success": False, "error": "Order is busy, try again"}
        logger.info("Order %s: Rp %d given back (%s)", order_id, given_back, state)
        return {"success": True, "order_id": order_id, "status": state}

    async def refund_payment(self, order_id: str, amount: Optional[int] = None) -> Dict[str, Any]:
        """Refund a settled payment (admin-only at the route layer)."""
        if not self.server_key:
            raise ValueError("Midtrans server key not configured")

        try:
            refund_data: Dict[str, Any] = {}
            if amount:
                refund_data["amount"] = amount

            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.post(
                    f"{self.api_url}/v2/{order_id}/refund",
                    json=refund_data,
                    headers=self._get_headers(),
                )
                response.raise_for_status()
                result = response.json()

            logger.info("Refund processed: %s", order_id)
            # Midtrans also notifies; recording twice is harmless.
            await self.record_refund(order_id)
            return {
                "success": True,
                "order_id": order_id,
                "refund_id": result.get("refund_id"),
                "refund_amount": result.get("refund_amount"),
            }

        except httpx.HTTPStatusError as e:
            logger.error("Refund API error for %s: %s", order_id, e.response.status_code)
            return {"success": False, "error": f"Refund rejected ({e.response.status_code})"}
        except Exception as e:
            logger.error("Error refunding %s: %s", order_id, e)
            return {"success": False, "error": "Could not reach payment gateway"}

    # ------------------------------------------------------------------
    # Misc
    # ------------------------------------------------------------------

    @property
    def pay_api_url(self) -> str:
        """Host Midtrans documents for Google Pay charges and JWTs."""
        return "https://panapi.midtrans.com" if self.is_production else "https://panapi.sandbox.midtrans.com"

    async def create_google_pay_jwt(self, merchant_origin: str) -> Optional[str]:
        """
        Exchange the checkout's origin for the authJwt Google Pay's button
        needs (Midtrans' partner flow, so no per-domain registration with
        Google). The sandbox does not need one.
        """
        if not self.is_production:
            return None
        import base64

        basic = base64.b64encode(f"{self.client_key}:".encode()).decode()
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(
                f"{self.pay_api_url}/google_auth",
                json={"merchantOrigin": merchant_origin},
                headers={"Authorization": f"Basic {basic}", "Accept": "application/json"},
            )
            response.raise_for_status()
            return response.json().get("authJwt")

    def get_client_key(self) -> Optional[str]:
        """The Snap client key, safe to expose to the browser."""
        return self.client_key

    def is_configured(self) -> bool:
        """Whether both Midtrans keys are present."""
        return bool(self.server_key and self.client_key)

    @property
    def snap_js_url(self) -> str:
        """The Snap.js bundle matching the active environment."""
        return f"{self.snap_url}/snap/snap.js"


def hmac_compare(a: str, b: str) -> bool:
    """Constant-time string comparison."""
    import hmac

    return hmac.compare_digest(a.lower(), b.lower())


# Global service instance
midtrans_service = MidtransPaymentService()

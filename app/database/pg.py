"""
Postgres access for avry-payments.

The service historically persisted everything as JSON files (see db_service).
Money records and the FX audit trail need real transactions, row locking and
queryability, so those live here instead.

Follows the same shape as avry-backend's credit_service: synchronous psycopg2 per
call, because the production entrypoint doesn't run an async pool lifespan. Calls
are short and infrequent relative to request volume, so the simplicity is worth
more than pooling here.
"""

from __future__ import annotations

import logging
import os
import threading
from contextlib import contextmanager

logger = logging.getLogger(__name__)

_schema_lock = threading.Lock()
_schema_ready = False

_SCHEMA_SQL = """
CREATE SCHEMA IF NOT EXISTS billing;

-- Every FX poll, kept as an audit trail and as the series behind the admin graph.
-- `market_rate` is what the provider published; `billing_rate` is what we
-- actually charge (market + margin). Storing both means a past charge can always
-- be explained.
CREATE TABLE IF NOT EXISTS billing.fx_rates (
    id                  BIGSERIAL PRIMARY KEY,
    base_code           TEXT        NOT NULL DEFAULT 'USD',
    quote_code          TEXT        NOT NULL DEFAULT 'IDR',
    market_rate         NUMERIC(14,6) NOT NULL,
    billing_rate        INTEGER     NOT NULL,
    margin_percent      NUMERIC(6,3) NOT NULL,
    provider            TEXT,
    provider_updated_at TIMESTAMPTZ,
    fetched_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS fx_rates_fetched_idx
    ON billing.fx_rates (quote_code, fetched_at DESC);

-- The payment ledger. Keyed on the Midtrans order id, which is the natural
-- idempotency key: one order can only ever be settled once.
CREATE TABLE IF NOT EXISTS billing.payment_orders (
    order_id                TEXT PRIMARY KEY,
    payment_id              TEXT NOT NULL UNIQUE,
    user_id                 TEXT NOT NULL,
    product                 TEXT NOT NULL,
    amount_usd              NUMERIC(12,2) NOT NULL CHECK (amount_usd > 0),
    -- NULL means "not known" (legacy rows imported from the JSON store);
    -- a present value must still be positive.
    amount_idr              BIGINT        CHECK (amount_idr IS NULL OR amount_idr > 0),
    usd_idr_rate            INTEGER,
    status                  TEXT NOT NULL DEFAULT 'pending',
    payment_method          TEXT NOT NULL DEFAULT 'midtrans',
    payment_type            TEXT,
    transaction_status      TEXT,
    fraud_status            TEXT,
    midtrans_transaction_id TEXT,
    customer_email          TEXT,
    is_mock                 BOOLEAN NOT NULL DEFAULT false,
    granted_at              TIMESTAMPTZ,
    grant_detail            JSONB,
    grant_error             TEXT,
    gateway_response        JSONB,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS payment_orders_user_idx    ON billing.payment_orders (user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS payment_orders_status_idx  ON billing.payment_orders (status);
CREATE INDEX IF NOT EXISTS payment_orders_created_idx ON billing.payment_orders (created_at DESC);
CREATE INDEX IF NOT EXISTS payment_orders_product_idx ON billing.payment_orders (product);

-- In-app notifications for both end users and admins.
CREATE TABLE IF NOT EXISTS billing.notifications (
    id         BIGSERIAL PRIMARY KEY,
    audience   TEXT NOT NULL,              -- 'user' | 'admin'
    user_id    TEXT,                       -- NULL for admin-wide notices
    type       TEXT NOT NULL,              -- e.g. 'payment_settled'
    title      TEXT NOT NULL,
    body       TEXT,
    meta       JSONB,
    read_at    TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS notifications_user_idx
    ON billing.notifications (audience, user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS notifications_unread_idx
    ON billing.notifications (audience, read_at, created_at DESC);

-- Human-facing invoice numbers, assigned only when an order actually settles:
-- an abandoned checkout must not consume a number, or the sequence develops
-- gaps that look like missing invoices to an accountant.
CREATE SEQUENCE IF NOT EXISTS billing.invoice_seq;
ALTER TABLE billing.payment_orders
    ADD COLUMN IF NOT EXISTS invoice_number TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS payment_orders_invoice_number_idx
    ON billing.payment_orders (invoice_number)
    WHERE invoice_number IS NOT NULL;

-- Promo codes. Redemptions are not stored separately: they are derived from
-- payment_orders.promo_code, so a count can never drift from the ledger.
CREATE TABLE IF NOT EXISTS billing.promo_codes (
    code            TEXT PRIMARY KEY,
    discount_type   TEXT NOT NULL CHECK (discount_type IN ('percent', 'fixed_usd')),
    discount_value  NUMERIC(10,2) NOT NULL CHECK (discount_value > 0),
    -- NULL = unlimited
    max_redemptions INTEGER CHECK (max_redemptions IS NULL OR max_redemptions > 0),
    per_user_limit  INTEGER NOT NULL DEFAULT 1 CHECK (per_user_limit > 0),
    valid_from      TIMESTAMPTZ,
    expires_at      TIMESTAMPTZ,
    -- NULL = every discountable product; otherwise canonical product ids / prefixes
    products        TEXT[],
    active          BOOLEAN NOT NULL DEFAULT true,
    campaign        TEXT,
    note            TEXT,
    created_by      TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS promo_codes_campaign_idx ON billing.promo_codes (campaign);

-- `amount_usd` stays "what the customer was charged"; the list price and the
-- discount are kept beside it so an order with a promo remains explainable and
-- the entitlement is still granted at list value.
ALTER TABLE billing.payment_orders
    ADD COLUMN IF NOT EXISTS promo_code      TEXT,
    ADD COLUMN IF NOT EXISTS discount_usd    NUMERIC(12,2) NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS list_amount_usd NUMERIC(12,2);
-- Rupiah given back through Midtrans (refund or chargeback) after settlement.
ALTER TABLE billing.payment_orders
    ADD COLUMN IF NOT EXISTS refunded_idr BIGINT NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS payment_orders_promo_idx
    ON billing.payment_orders (promo_code)
    WHERE promo_code IS NOT NULL;

-- How many different customers may use a code (NULL = unlimited). Distinct
-- from max_redemptions, which counts uses: with per_user_limit > 1 the two
-- differ. Enforced like max_redemptions, under the code's row lock.
ALTER TABLE billing.promo_codes
    ADD COLUMN IF NOT EXISTS max_customers INTEGER
        CHECK (max_customers IS NULL OR max_customers > 0);

-- Who a code was issued to (an affiliate, reseller or partner), so lead
-- conversion can be reported per affiliate rather than per code.
ALTER TABLE billing.promo_codes
    ADD COLUMN IF NOT EXISTS affiliate_name    TEXT,
    ADD COLUMN IF NOT EXISTS affiliate_company TEXT;
-- The partner account (avry-backend identity.users id) a code was issued
-- to, when the affiliate is one of our distributor partners; and the email
-- of the admin who created the code (created_by holds only their user id).
ALTER TABLE billing.promo_codes
    ADD COLUMN IF NOT EXISTS affiliate_partner_id TEXT,
    ADD COLUMN IF NOT EXISTS created_by_email     TEXT;
CREATE INDEX IF NOT EXISTS promo_codes_affiliate_idx
    ON billing.promo_codes (affiliate_company, affiliate_name);

-- Top of the funnel: a signed-in customer applied a code at checkout. Orders
-- (the middle and bottom of the funnel) are already in payment_orders, so only
-- the step that never reaches the ledger is recorded here. One row per apply;
-- reports count distinct users.
CREATE TABLE IF NOT EXISTS billing.promo_code_events (
    id          BIGSERIAL PRIMARY KEY,
    code        TEXT NOT NULL,
    user_id     TEXT NOT NULL,
    email       TEXT,
    product     TEXT,
    valid       BOOLEAN NOT NULL,
    reason      TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS promo_code_events_code_idx
    ON billing.promo_code_events (code, created_at DESC);

-- A 100% promo makes a free order (payment_method 'promo_free'): recorded at
-- zero and granted without Midtrans. Every other path still prices above
-- Midtrans' floor in code (pricing.resolve_charge), so only the sign changes.
ALTER TABLE billing.payment_orders
    DROP CONSTRAINT IF EXISTS payment_orders_amount_usd_check,
    ADD CONSTRAINT payment_orders_amount_usd_check CHECK (amount_usd >= 0),
    DROP CONSTRAINT IF EXISTS payment_orders_amount_idr_check,
    ADD CONSTRAINT payment_orders_amount_idr_check
        CHECK (amount_idr IS NULL OR amount_idr >= 0);
-- What the customer chose at checkout, and the card, wallet or bank Midtrans
-- reported for it. Both are printed on the receipt.
ALTER TABLE billing.payment_orders
    ADD COLUMN IF NOT EXISTS payment_channel TEXT,
    ADD COLUMN IF NOT EXISTS payment_detail  TEXT;

-- Wallet balances and their audit trail. These were JSON files inside the
-- container, which every rebuild discarded.
CREATE TABLE IF NOT EXISTS billing.wallets (
    wallet_id           TEXT PRIMARY KEY,
    user_id             TEXT NOT NULL UNIQUE,
    balance             NUMERIC(12,2) NOT NULL DEFAULT 0,
    total_topup         NUMERIC(12,2) NOT NULL DEFAULT 0,
    total_spent         NUMERIC(12,2) NOT NULL DEFAULT 0,
    total_refunded      NUMERIC(12,2) NOT NULL DEFAULT 0,
    currency            TEXT NOT NULL DEFAULT 'USD',
    is_active           BOOLEAN NOT NULL DEFAULT true,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_transaction_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS billing.wallet_transactions (
    transaction_id TEXT PRIMARY KEY,
    user_id        TEXT NOT NULL,
    type           TEXT NOT NULL,
    amount         NUMERIC(12,2) NOT NULL,
    balance_before NUMERIC(12,2) NOT NULL,
    balance_after  NUMERIC(12,2) NOT NULL,
    description    TEXT NOT NULL,
    reference_id   TEXT,
    status         TEXT NOT NULL DEFAULT 'completed',
    metadata       JSONB,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS wallet_transactions_user_idx
    ON billing.wallet_transactions (user_id, created_at DESC);
-- One order can only ever credit a wallet once.
CREATE UNIQUE INDEX IF NOT EXISTS wallet_transactions_topup_ref_idx
    ON billing.wallet_transactions (reference_id) WHERE type = 'topup';

-- Distributor affiliate programme. A PIN is an admin's permission for one
-- distributor company to create affiliate codes: it fixes the discount and
-- products and caps how many affiliates it can create. Only a salted hash is
-- stored; the PIN itself is shown to the admin once.
CREATE TABLE IF NOT EXISTS billing.partner_pins (
    id               TEXT PRIMARY KEY,
    partner_id       TEXT NOT NULL,
    company_name     TEXT NOT NULL,
    pin_hash         TEXT NOT NULL,
    pin_salt         TEXT NOT NULL,
    pin_hint         TEXT NOT NULL,
    discount_type    TEXT NOT NULL CHECK (discount_type IN ('percent', 'fixed_usd')),
    discount_value   NUMERIC(10,2) NOT NULL CHECK (discount_value > 0),
    products         TEXT[],
    max_affiliates   INTEGER NOT NULL CHECK (max_affiliates > 0),
    max_customers    INTEGER CHECK (max_customers IS NULL OR max_customers > 0),
    expires_at       TIMESTAMPTZ,
    code_expires_at  TIMESTAMPTZ,
    failed_attempts  INTEGER NOT NULL DEFAULT 0,
    locked_until     TIMESTAMPTZ,
    revoked_at       TIMESTAMPTZ,
    created_by       TEXT,
    created_by_email TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- One live PIN per distributor company.
CREATE UNIQUE INDEX IF NOT EXISTS partner_pins_live_idx
    ON billing.partner_pins (lower(company_name)) WHERE revoked_at IS NULL;

CREATE TABLE IF NOT EXISTS billing.partner_affiliates (
    id                  TEXT PRIMARY KEY,
    company_name        TEXT NOT NULL,
    pin_id              TEXT NOT NULL REFERENCES billing.partner_pins (id),
    name                TEXT NOT NULL,
    email               TEXT,
    phone               TEXT,
    disabled_by_partner BOOLEAN NOT NULL DEFAULT false,
    created_by_email    TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- `name` is always "first last"; codes take their prefix from the two parts.
ALTER TABLE billing.partner_affiliates
    ADD COLUMN IF NOT EXISTS first_name TEXT,
    ADD COLUMN IF NOT EXISTS last_name  TEXT;
CREATE INDEX IF NOT EXISTS partner_affiliates_company_idx
    ON billing.partner_affiliates (lower(company_name));

-- The affiliate a code is dedicated to. A regenerated code keeps it, so the
-- affiliate's numbers carry across codes.
ALTER TABLE billing.promo_codes
    ADD COLUMN IF NOT EXISTS partner_affiliate_id TEXT;
CREATE INDEX IF NOT EXISTS promo_codes_partner_affiliate_idx
    ON billing.promo_codes (partner_affiliate_id)
    WHERE partner_affiliate_id IS NOT NULL;

-- Commission paid out to a distributor company, one row per month ('YYYY-MM',
-- Jakarta time). What is owed is derived from payment_orders; only what was
-- actually paid is stored, at the amount it was paid.
CREATE TABLE IF NOT EXISTS billing.partner_payouts (
    company_name  TEXT NOT NULL,
    month         TEXT NOT NULL CHECK (month ~ '^\\d{4}-\\d{2}$'),
    amount_usd    NUMERIC(12,2) NOT NULL CHECK (amount_usd > 0),
    amount_idr    BIGINT NOT NULL,
    note          TEXT,
    paid_by       TEXT,
    paid_by_email TEXT,
    paid_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS partner_payouts_month_idx
    ON billing.partner_payouts (lower(company_name), month);

-- Logins for partner.aivory.uk. Deliberately not identity.users: these open the
-- partner dashboard only (see distributor_repo.py).
CREATE TABLE IF NOT EXISTS billing.distributor_logins (
    id               TEXT PRIMARY KEY,
    company_name     TEXT NOT NULL,
    email            TEXT NOT NULL UNIQUE CHECK (email = lower(email)),
    password_hash    TEXT NOT NULL,
    password_salt    TEXT NOT NULL,
    is_active        BOOLEAN NOT NULL DEFAULT true,
    failed_attempts  INTEGER NOT NULL DEFAULT 0,
    locked_until     TIMESTAMPTZ,
    last_login_at    TIMESTAMPTZ,
    created_by_email TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS billing.distributor_sessions (
    token_hash TEXT PRIMARY KEY,
    login_id   TEXT NOT NULL REFERENCES billing.distributor_logins (id) ON DELETE CASCADE,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS distributor_sessions_login_idx
    ON billing.distributor_sessions (login_id);
CREATE TABLE IF NOT EXISTS billing.distributor_passkeys (
    credential_id TEXT PRIMARY KEY,
    login_id      TEXT NOT NULL REFERENCES billing.distributor_logins (id) ON DELETE CASCADE,
    public_key    TEXT NOT NULL,
    sign_count    BIGINT NOT NULL DEFAULT 0,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_used_at  TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS distributor_passkeys_login_idx
    ON billing.distributor_passkeys (login_id);
-- Passkey challenges already redeemed, so each works once.
CREATE TABLE IF NOT EXISTS billing.distributor_used_challenges (
    jti        TEXT PRIMARY KEY,
    expires_at TIMESTAMPTZ NOT NULL
);
"""


def dsn() -> str:
    """The Postgres DSN, or raise if the service isn't configured for it."""
    value = os.getenv("DATABASE_URL")
    if not value:
        raise RuntimeError("DATABASE_URL not set — Postgres-backed features unavailable")
    return value


def is_configured() -> bool:
    """Whether Postgres is available at all (lets callers degrade gracefully)."""
    return bool(os.getenv("DATABASE_URL"))


def connect():
    """Open a short-lived connection."""
    import psycopg2

    return psycopg2.connect(dsn(), connect_timeout=5)


def ensure_schema(conn=None) -> None:
    """
    Create the billing tables if they don't exist. Runs at most once per process.

    Idempotent and safe to call concurrently — the guard only avoids redundant
    round trips, and every statement is IF NOT EXISTS regardless.
    """
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        own = conn is None
        c = connect() if own else conn
        try:
            with c.cursor() as cur:
                cur.execute(_SCHEMA_SQL)
            c.commit()
            _schema_ready = True
            logger.info("billing schema ready")
        finally:
            if own:
                c.close()


@contextmanager
def cursor(commit: bool = True):
    """
    Yield a cursor on a fresh connection, committing on clean exit.

    Rolls back on any exception so a partially-applied money change can never be
    left behind.
    """
    conn = connect()
    try:
        ensure_schema(conn)
        with conn.cursor() as cur:
            yield cur
        if commit:
            conn.commit()
        else:
            conn.rollback()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

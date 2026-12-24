"""
Storage for the distributor affiliate programme: PINs, affiliates and their codes.

A distributor is a company: every `partner` login with the same company name
shares its PIN, affiliates and numbers (the same rule `partner_emails` uses).
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from app.database import pg, promo_repo

PIN_LENGTH = 6
MAX_FAILED_ATTEMPTS = 5
LOCK_MINUTES = 15
_PBKDF2_ROUNDS = 200_000

_PIN_COLUMNS = (
    "id, partner_id, company_name, pin_hint, discount_type, discount_value, products, "
    "max_affiliates, max_customers, expires_at, code_expires_at, locked_until, "
    "revoked_at, created_by_email, created_at"
)


class PartnerError(Exception):
    def __init__(self, status: int, reason: str, message: str):
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.message = message


def _iso(v):
    return v.isoformat() if v else None


def _hash(pin: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), _PBKDF2_ROUNDS).hex()


def _pin_row(r) -> Dict[str, Any]:
    return {
        "id": r[0],
        "partner_id": r[1],
        "company_name": r[2],
        "pin_hint": r[3],
        "discount_type": r[4],
        "discount_value": float(r[5]),
        "products": list(r[6]) if r[6] else None,
        "max_affiliates": r[7],
        "max_customers": r[8],
        "expires_at": _iso(r[9]),
        "code_expires_at": _iso(r[10]),
        "locked_until": _iso(r[11]),
        "revoked_at": _iso(r[12]),
        "created_by_email": r[13],
        "created_at": _iso(r[14]),
    }


# ── Partner accounts (avry-backend's identity.users, same database) ──────────

def partner_account(user_id: Optional[str]) -> Optional[Dict[str, str]]:
    """The active partner login behind `user_id`, else None."""
    if not user_id:
        return None
    with pg.cursor(commit=False) as cur:
        cur.execute(
            "SELECT id::text, lower(email), company_name FROM identity.users "
            "WHERE id::text = %s AND account_type = 'partner' AND is_active",
            (user_id,),
        )
        r = cur.fetchone()
    if not r or not (r[2] or "").strip():
        return None
    return {"id": r[0], "email": r[1], "company_name": r[2].strip()}


def superadmin_account(user_id: Optional[str]) -> Optional[Dict[str, str]]:
    """The active Aivory superadmin behind `user_id`, else None."""
    if not user_id:
        return None
    with pg.cursor(commit=False) as cur:
        cur.execute(
            "SELECT id::text, lower(email) FROM identity.users "
            "WHERE id::text = %s AND account_type = 'superadmin' AND is_active",
            (user_id,),
        )
        r = cur.fetchone()
    return {"id": r[0], "email": r[1]} if r else None


def distributors() -> List[Dict[str, str]]:
    """Every distributor company, represented by one of its active partner logins."""
    with pg.cursor(commit=False) as cur:
        cur.execute(
            "SELECT DISTINCT ON (lower(trim(company_name))) id::text, trim(company_name) "
            "FROM identity.users WHERE account_type = 'partner' AND is_active "
            "AND trim(COALESCE(company_name, '')) <> '' "
            "ORDER BY lower(trim(company_name)), id"
        )
        return [{"id": r[0], "company_name": r[1]} for r in cur.fetchall()]


# ── PINs ─────────────────────────────────────────────────────────────────────

def create_pin(company_name: str, partner_id: str, rules: Dict[str, Any],
               admin_id: Optional[str], admin_email: Optional[str]) -> Dict[str, Any]:
    """Issue a new PIN, revoking the company's previous one. Returns it in clear once."""
    pin = "".join(secrets.choice("0123456789") for _ in range(PIN_LENGTH))
    salt = secrets.token_hex(16)
    pin_id = uuid.uuid4().hex
    with pg.cursor() as cur:
        cur.execute(
            "UPDATE billing.partner_pins SET revoked_at = now() "
            "WHERE lower(company_name) = lower(%s) AND revoked_at IS NULL",
            (company_name,),
        )
        cur.execute(
            f"""
            INSERT INTO billing.partner_pins
                (id, partner_id, company_name, pin_hash, pin_salt, pin_hint,
                 discount_type, discount_value, products, max_affiliates,
                 max_customers, expires_at, code_expires_at, created_by, created_by_email)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING {_PIN_COLUMNS}
            """,
            (
                pin_id, partner_id, company_name, _hash(pin, salt), salt, pin[-2:],
                rules["discount_type"], rules["discount_value"], rules.get("products"),
                rules["max_affiliates"], rules.get("max_customers"),
                rules.get("expires_at"), rules.get("code_expires_at"),
                admin_id, admin_email,
            ),
        )
        row = _pin_row(cur.fetchone())
    return {**row, "pin": pin, "used_affiliates": 0}


def list_pins() -> List[Dict[str, Any]]:
    cols = ", ".join(f"p.{c.strip()}" for c in _PIN_COLUMNS.split(","))
    with pg.cursor(commit=False) as cur:
        cur.execute(
            f"""
            SELECT {cols},
                   (SELECT count(*) FROM billing.partner_affiliates a WHERE a.pin_id = p.id)
            FROM billing.partner_pins p
            ORDER BY p.created_at DESC
            LIMIT 500
            """
        )
        return [{**_pin_row(r[:-1]), "used_affiliates": int(r[-1])} for r in cur.fetchall()]


def live_pin(company_name: str) -> Optional[Dict[str, Any]]:
    """The company's unrevoked PIN (possibly expired), with how much of it is used."""
    with pg.cursor(commit=False) as cur:
        cur.execute(
            f"SELECT {_PIN_COLUMNS} FROM billing.partner_pins "
            "WHERE lower(company_name) = lower(%s) AND revoked_at IS NULL",
            (company_name,),
        )
        r = cur.fetchone()
        if not r:
            return None
        pin = _pin_row(r)
        cur.execute("SELECT count(*) FROM billing.partner_affiliates WHERE pin_id = %s", (pin["id"],))
        pin["used_affiliates"] = int(cur.fetchone()[0])
    return pin


def revoke_pin(pin_id: str, deactivate_codes: bool) -> int:
    """Revoke a PIN; optionally switch off every code created with it."""
    with pg.cursor() as cur:
        cur.execute(
            "UPDATE billing.partner_pins SET revoked_at = COALESCE(revoked_at, now()) "
            "WHERE id = %s RETURNING id",
            (pin_id,),
        )
        if not cur.fetchone():
            raise PartnerError(404, "not_found", "PIN not found")
        if not deactivate_codes:
            return 0
        # Admin-disabled from here on: the distributor cannot switch these back.
        cur.execute(
            "UPDATE billing.partner_affiliates SET disabled_by_partner = false WHERE pin_id = %s",
            (pin_id,),
        )
        cur.execute(
            "UPDATE billing.promo_codes c SET active = false, updated_at = now() "
            "FROM billing.partner_affiliates a "
            "WHERE c.partner_affiliate_id = a.id AND a.pin_id = %s AND c.active",
            (pin_id,),
        )
        return cur.rowcount


def check_pin(company_name: str, pin: str) -> str:
    """
    Verify `pin` against the company's live PIN and return the PIN's id.

    Failed attempts are counted under a row lock and committed before the error
    is raised, so guesses cannot be run in parallel to dodge the lockout.
    """
    error: Optional[PartnerError] = None
    pin_id = ""
    with pg.cursor() as cur:
        cur.execute(
            "SELECT id, pin_hash, pin_salt, failed_attempts, locked_until, expires_at "
            "FROM billing.partner_pins "
            "WHERE lower(company_name) = lower(%s) AND revoked_at IS NULL FOR UPDATE",
            (company_name,),
        )
        r = cur.fetchone()
        now = datetime.now(timezone.utc)
        if not r:
            error = PartnerError(403, "no_pin", "No active PIN. Ask the Aivory team for one.")
        elif r[5] and r[5] <= now:
            error = PartnerError(403, "pin_expired", "Your PIN has expired. Ask Aivory for a new one.")
        elif r[4] and r[4] > now:
            error = PartnerError(429, "pin_locked", "Too many wrong PINs. Try again in a few minutes.")
        elif not hmac.compare_digest(_hash(pin, r[2]), r[1]):
            failed = r[3] + 1
            lock = failed >= MAX_FAILED_ATTEMPTS
            cur.execute(
                "UPDATE billing.partner_pins SET failed_attempts = %s, "
                "locked_until = CASE WHEN %s THEN now() + make_interval(mins => %s) "
                "ELSE locked_until END WHERE id = %s",
                (0 if lock else failed, lock, LOCK_MINUTES, r[0]),
            )
            error = (
                PartnerError(429, "pin_locked", "Too many wrong PINs. Try again in a few minutes.")
                if lock else PartnerError(403, "wrong_pin", "Wrong PIN.")
            )
        else:
            pin_id = r[0]
            cur.execute(
                "UPDATE billing.partner_pins SET failed_attempts = 0, locked_until = NULL "
                "WHERE id = %s",
                (r[0],),
            )
    if error:
        raise error
    return pin_id


# ── Affiliates ───────────────────────────────────────────────────────────────

def create_affiliate(pin_id: str, account: Dict[str, str], first_name: str,
                     last_name: str, email: str, phone: str) -> str:
    """
    Create an affiliate and their dedicated code in one transaction. The PIN row
    stays locked while the quota is counted, so two requests cannot both take
    the last slot. Returns the affiliate id.
    """
    from app.services import promo

    company = promo_repo.canonical_affiliate("affiliate_company", account["company_name"])
    affiliate_id = uuid.uuid4().hex
    name = f"{first_name} {last_name}"
    prefix = promo.affiliate_initials(first_name, last_name)
    with pg.cursor() as cur:
        cur.execute(
            f"SELECT {_PIN_COLUMNS} FROM billing.partner_pins WHERE id = %s FOR UPDATE",
            (pin_id,),
        )
        rules = _pin_row(cur.fetchone())
        if rules["revoked_at"]:
            raise PartnerError(403, "no_pin", "This PIN was just revoked. Ask Aivory for a new one.")
        cur.execute("SELECT count(*) FROM billing.partner_affiliates WHERE pin_id = %s", (pin_id,))
        if int(cur.fetchone()[0]) >= rules["max_affiliates"]:
            raise PartnerError(
                409, "quota_reached",
                f"This PIN's limit of {rules['max_affiliates']} affiliates is used up. "
                "Ask Aivory for a new PIN.",
            )
        cur.execute(
            "INSERT INTO billing.partner_affiliates "
            "(id, company_name, pin_id, name, first_name, last_name, email, phone, created_by_email) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (affiliate_id, account["company_name"], pin_id, name, first_name, last_name,
             email, phone, account["email"]),
        )
        for _ in range(3):  # a random code can collide, rarely
            cur.execute(
                """
                INSERT INTO billing.promo_codes
                    (code, discount_type, discount_value, max_customers, per_user_limit,
                     expires_at, products, campaign, created_by, created_by_email,
                     affiliate_name, affiliate_company, affiliate_partner_id,
                     partner_affiliate_id)
                VALUES (%s,%s,%s,%s,1,%s,%s,'distributor',%s,%s,%s,%s,%s,%s)
                ON CONFLICT (code) DO NOTHING RETURNING code
                """,
                (
                    promo.generate_code(prefix), rules["discount_type"], rules["discount_value"],
                    rules["max_customers"], rules["code_expires_at"], rules["products"],
                    account.get("actor_id") or account["id"], account["email"],
                    name, company, account["id"], affiliate_id,
                ),
            )
            if cur.fetchone():
                return affiliate_id
        raise PartnerError(503, "code_collision", "Could not create a code. Please try again.")


def carry_affiliate(old_code: str, new_code: str) -> None:
    """A regenerated code belongs to the same affiliate as the one it replaces."""
    with pg.cursor() as cur:
        cur.execute(
            "UPDATE billing.promo_codes n SET partner_affiliate_id = o.partner_affiliate_id "
            "FROM billing.promo_codes o "
            "WHERE n.code = %s AND o.code = %s AND o.partner_affiliate_id IS NOT NULL",
            (new_code, old_code),
        )


def update_affiliate(company_name: str, affiliate_id: str, fields: Dict[str, Any],
                     by_aivory: bool = False) -> None:
    """
    Edit contact details, or switch the affiliate's code off and on again. A
    code Aivory switched off can only be switched back on by Aivory.
    """
    with pg.cursor() as cur:
        cur.execute(
            "SELECT disabled_by_partner FROM billing.partner_affiliates "
            "WHERE id = %s AND lower(company_name) = lower(%s) FOR UPDATE",
            (affiliate_id, company_name),
        )
        r = cur.fetchone()
        if not r:
            raise PartnerError(404, "not_found", "Affiliate not found")
        disabled_by_partner = r[0]

        cur.execute(
            "SELECT code, active FROM billing.promo_codes WHERE partner_affiliate_id = %s "
            "ORDER BY created_at DESC, code LIMIT 1",
            (affiliate_id,),
        )
        code = cur.fetchone()
        active = fields.pop("active", None)
        if active is not None and code and bool(code[1]) != active:
            if active and not disabled_by_partner and not by_aivory:
                raise PartnerError(
                    409, "disabled_by_aivory",
                    "Aivory switched this code off. Contact the Aivory team to restore it.",
                )
            cur.execute(
                "UPDATE billing.promo_codes SET active = %s, updated_at = now() WHERE code = %s",
                (active, code[0]),
            )
            cur.execute(
                "UPDATE billing.partner_affiliates SET disabled_by_partner = %s WHERE id = %s",
                (not active and not by_aivory, affiliate_id),
            )

        fields = {k: v for k, v in fields.items() if k in ("first_name", "last_name", "email", "phone")}
        if fields:
            sets = ", ".join(f"{k} = %s" for k in fields)
            cur.execute(
                f"UPDATE billing.partner_affiliates SET {sets} WHERE id = %s",
                (*fields.values(), affiliate_id),
            )
            if "first_name" in fields or "last_name" in fields:
                # The code itself stays: customers may already have it.
                cur.execute(
                    "UPDATE billing.partner_affiliates SET name = concat_ws(' ', first_name, last_name) "
                    "WHERE id = %s RETURNING name",
                    (affiliate_id,),
                )
                cur.execute(
                    "UPDATE billing.promo_codes SET affiliate_name = %s WHERE partner_affiliate_id = %s",
                    (cur.fetchone()[0], affiliate_id),
                )


# Funnel over all of one affiliate's codes, matching promo_repo's definitions:
# "applied" is every customer who used the code at all.
_PAID = promo_repo._PAID
_AFFILIATES_SQL = f"""
    SELECT a.id, a.name, a.email, a.phone, a.created_at, a.disabled_by_partner,
           cur.code, cur.active, cur.expires_at,
           (SELECT count(*) FROM (
                SELECT e.user_id FROM billing.promo_code_events e
                  JOIN billing.promo_codes c ON c.code = e.code
                 WHERE c.partner_affiliate_id = a.id
                UNION
                SELECT o.user_id FROM billing.payment_orders o
                  JOIN billing.promo_codes c ON c.code = o.promo_code
                 WHERE c.partner_affiliate_id = a.id
           ) leads),
           s.checkout_users, s.paid_users, s.revenue_usd, a.first_name, a.last_name,
           a.company_name
    FROM billing.partner_affiliates a
    LEFT JOIN LATERAL (
        SELECT code, active, expires_at FROM billing.promo_codes
         WHERE partner_affiliate_id = a.id ORDER BY created_at DESC, code LIMIT 1
    ) cur ON true
    LEFT JOIN LATERAL (
        SELECT count(DISTINCT o.user_id) AS checkout_users,
               count(DISTINCT o.user_id) FILTER (WHERE {_PAID}) AS paid_users,
               COALESCE(sum(o.amount_usd) FILTER (WHERE {_PAID}), 0) AS revenue_usd
          FROM billing.payment_orders o
          JOIN billing.promo_codes c ON c.code = o.promo_code
         WHERE c.partner_affiliate_id = a.id
    ) s ON true
    WHERE %(company)s::text IS NULL OR lower(a.company_name) = lower(%(company)s)
    ORDER BY a.created_at DESC, a.id
"""


def affiliates(company_name: Optional[str]) -> List[Dict[str, Any]]:
    """One company's affiliates with their results, or everyone's for None (admin only)."""
    with pg.cursor(commit=False) as cur:
        cur.execute(_AFFILIATES_SQL, {"company": company_name})
        rows = cur.fetchall()
    out = []
    for r in rows:
        applied, paid = int(r[9]), int(r[11])
        out.append({
            "id": r[0], "name": r[1], "first_name": r[13], "last_name": r[14],
            "company_name": r[15], "email": r[2], "phone": r[3],
            "created_at": _iso(r[4]), "disabled_by_partner": bool(r[5]),
            "code": r[6], "active": bool(r[7]), "code_expires_at": _iso(r[8]),
            "applied_users": applied, "checkout_users": int(r[10]), "paid_users": paid,
            "revenue_usd": float(r[12]),
            "conversion_rate": round(paid / applied, 4) if applied else 0.0,
        })
    return out


def mask_email(email: Optional[str]) -> Optional[str]:
    """Distributors see that a lead converted, not who the customer is."""
    if not email or "@" not in email:
        return None
    local, domain = email.split("@", 1)
    return f"{local[:2]}***@{domain}"


def affiliate_leads(company_name: str, affiliate_id: str) -> List[Dict[str, Any]]:
    with pg.cursor(commit=False) as cur:
        cur.execute(
            "SELECT c.code FROM billing.partner_affiliates a "
            "LEFT JOIN billing.promo_codes c ON c.partner_affiliate_id = a.id "
            "WHERE a.id = %s AND lower(a.company_name) = lower(%s)",
            (affiliate_id, company_name),
        )
        rows = cur.fetchall()
    if not rows:
        raise PartnerError(404, "not_found", "Affiliate not found")

    rank = {"applied": 1, "checkout": 2, "paid": 3}
    best: Dict[str, Dict[str, Any]] = {}
    for (code,) in rows:
        for lead in promo_repo.leads(code) if code else []:
            seen = best.get(lead["user_id"])
            if not seen or rank[lead["stage"]] > rank[seen["stage"]]:
                best[lead["user_id"]] = lead
    ordered = sorted(
        best.values(), key=lambda l: (rank[l["stage"]], l["last_seen_at"] or ""), reverse=True
    )
    return [
        {
            "email": mask_email(l["email"]),
            "stage": l["stage"],
            "product": l["product"],
            "amount_usd": l["amount_usd"],
            "last_seen_at": l["last_seen_at"],
        }
        for l in ordered
    ]

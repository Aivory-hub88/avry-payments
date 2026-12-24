"""Ledger reads for distributor commission, and the record of payouts made."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional

from app.database import pg
from app.database.partner_repo import PartnerError
from app.services import commission

# Every settled order of every customer who ever used a distributor code, at the
# money Aivory kept: a refund lowers it, to nothing when the refund is full.
_ORDERS_SQL = """
    WITH paid AS (
        SELECT o.order_id, o.user_id, o.product,
               CASE WHEN o.refunded_idr = 0 THEN o.amount_usd
                    ELSE COALESCE(round(o.amount_usd * (o.amount_idr - o.refunded_idr) / nullif(o.amount_idr, 0), 2), 0)
               END AS amount_usd,
               COALESCE(o.amount_idr, 0) - o.refunded_idr AS amount_idr,
               COALESCE(o.granted_at, o.created_at) AS paid_at,
               lower(trim(a.company_name)) AS company, a.id AS affiliate_id
          FROM billing.payment_orders o
          LEFT JOIN billing.promo_codes c ON c.code = o.promo_code
          LEFT JOIN billing.partner_affiliates a ON a.id = c.partner_affiliate_id
         WHERE (o.status = 'paid' OR o.granted_at IS NOT NULL) AND NOT o.is_mock
    )
    SELECT order_id, user_id, product, amount_usd, amount_idr, paid_at, company, affiliate_id
      FROM paid
     WHERE user_id IN (SELECT user_id FROM paid WHERE company IS NOT NULL)
"""

_PAYOUT_COLUMNS = "company_name, month, amount_usd, amount_idr, note, paid_by_email, paid_at"


def _payout(r) -> Dict[str, Any]:
    return {
        "amount_usd": float(r[2]), "amount_idr": int(r[3]), "note": r[4],
        "paid_by_email": r[5], "paid_at": r[6].isoformat(),
    }


def statements(company_name: Optional[str] = None) -> List[Dict[str, Any]]:
    """
    Each distributor's commission by month, newest first. The running month is
    always there, so a distributor sees its tier before its first sale.
    """
    with pg.cursor(commit=False) as cur:
        cur.execute(_ORDERS_SQL)
        orders = [
            commission.Order(r[0], r[1], r[2], Decimal(r[3]), int(r[4]), r[5], r[6], r[7])
            for r in cur.fetchall()
        ]
        cur.execute(
            "SELECT DISTINCT ON (lower(trim(company_name))) lower(trim(company_name)), trim(company_name) "
            "FROM billing.partner_affiliates ORDER BY lower(trim(company_name)), created_at"
        )
        companies = dict(cur.fetchall())
        cur.execute("SELECT id, name FROM billing.partner_affiliates")
        names = dict(cur.fetchall())
        cur.execute(f"SELECT {_PAYOUT_COLUMNS} FROM billing.partner_payouts")
        payouts = {(r[0].lower(), r[1]): _payout(r) for r in cur.fetchall()}

    if company_name is not None:
        key = company_name.strip().lower()
        companies = {key: companies.get(key, company_name.strip())}

    earned = commission.compute(orders)
    this_month = commission.month_of(datetime.now(timezone.utc))
    out = []
    for key, name in sorted(companies.items()):
        months = earned.get(key, {})
        paid_months = {m for c, m in payouts if c == key}
        rows = []
        for month in sorted({this_month, *months, *paid_months}, reverse=True):
            m = months.get(month) or {**commission._empty(), "tier": commission.TIERS[0], "affiliates": {}}
            rows.append({
                "month": month,
                "closed": month < this_month,
                "tier": m["tier"].name,
                "new_customers": m["new_customers"],
                "sales_usd": float(m["sales_usd"]),
                "commission_usd": float(m["commission_usd"]),
                "commission_idr": m["commission_idr"],
                "payout": payouts.get((key, month)),
                "affiliates": sorted(
                    (
                        {
                            "id": affiliate_id, "name": names.get(affiliate_id, "Removed affiliate"),
                            "new_customers": a["new_customers"], "sales_usd": float(a["sales_usd"]),
                            "commission_usd": float(a["commission_usd"]),
                            "commission_idr": a["commission_idr"],
                        }
                        for affiliate_id, a in m["affiliates"].items()
                    ),
                    key=lambda a: (-a["commission_usd"], a["name"]),
                ),
            })
        out.append({"company_name": name, "months": rows})
    return out


def record_payout(company_name: str, month: str, expected_usd: float, note: Optional[str],
                  admin_id: Optional[str], admin_email: Optional[str]) -> Dict[str, Any]:
    """
    Note that a finished month's commission has been paid. The amount is worked
    out here; `expected_usd` is what the admin saw, and a difference is refused
    rather than recorded as something other than what was transferred.
    """
    statement = statements(company_name)[0]
    row = next((m for m in statement["months"] if m["month"] == month), None)
    if not row or row["commission_usd"] <= 0:
        raise PartnerError(404, "nothing_due", "There is no commission for that month.")
    if not row["closed"]:
        raise PartnerError(409, "month_open", "This month is still running. Pay it once it has ended.")
    if row["payout"]:
        raise PartnerError(409, "already_paid", "This month is already marked as paid.")
    if round(expected_usd, 2) != row["commission_usd"]:
        raise PartnerError(409, "amount_changed", "The amount has changed. Reload and check it again.")
    with pg.cursor() as cur:
        cur.execute(
            f"""
            INSERT INTO billing.partner_payouts
                (company_name, month, amount_usd, amount_idr, note, paid_by, paid_by_email)
            VALUES (%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT DO NOTHING RETURNING {_PAYOUT_COLUMNS}
            """,
            (statement["company_name"], month, row["commission_usd"], row["commission_idr"],
             note, admin_id, admin_email),
        )
        r = cur.fetchone()
    if not r:
        raise PartnerError(409, "already_paid", "This month is already marked as paid.")
    return _payout(r)


def delete_payout(company_name: str, month: str) -> None:
    """Undo a month marked as paid by mistake."""
    with pg.cursor() as cur:
        cur.execute(
            "DELETE FROM billing.partner_payouts WHERE lower(company_name) = lower(%s) AND month = %s",
            (company_name.strip(), month),
        )
        if not cur.rowcount:
            raise PartnerError(404, "not_found", "That month is not marked as paid.")

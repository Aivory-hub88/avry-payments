"""
Distributor commission.

Commission is derived from the payment ledger, never stored, so it cannot drift
from what customers actually paid. Only the payouts Aivory has made are recorded
(billing.partner_payouts).

The rules (programme of August 2026, applied to distributors):

- A customer belongs to the distributor whose code they used on their first ever
  order, and counts as new in the month they first paid money. Customers Aivory
  already had earn nobody commission.
- The tier is set by how many new customers the distributor brings in a calendar
  month (Jakarta time), and its rates apply to that whole month.
- One-time products earn when bought with one of the distributor's codes.
- Plans earn on every payment, code or not (a code works once per customer, so
  renewals never carry one), until the tier's number of months has been paid
  for. The tier of the month the customer joined sets that number. An annual
  plan is one payment for twelve months and earns on the whole amount.
- The base is the money Aivory kept: after the annual discount, the code's
  discount and any refund.
- Enterprise deals are sold by hand for a flat bonus, so they are not here.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Dict, Iterable, List, Optional
from zoneinfo import ZoneInfo

from app.services import pricing

TIMEZONE = ZoneInfo("Asia/Jakarta")


@dataclass(frozen=True)
class Tier:
    name: str
    min_customers: int
    one_time_percent: int
    recurring_percent: int
    recurring_months: int


TIERS = (
    Tier("Starter", 0, 10, 8, 3),
    Tier("Active", 3, 15, 12, 6),
    Tier("Priority", 7, 20, 15, 9),
    Tier("Elite", 15, 25, 18, 9),
)


@dataclass(frozen=True)
class Order:
    """A settled order (free ones included) and the affiliate behind its code, if any."""

    order_id: str
    user_id: str
    product: str
    amount_usd: Decimal
    amount_idr: int
    paid_at: datetime
    company: Optional[str] = None
    affiliate_id: Optional[str] = None


def tier_for(new_customers: int) -> Tier:
    return next(t for t in reversed(TIERS) if new_customers >= t.min_customers)


def month_of(moment: datetime) -> str:
    return moment.astimezone(TIMEZONE).strftime("%Y-%m")


def plan_months(product: str) -> Optional[int]:
    """How many months a plan payment covers, or None for a one-time product."""
    key = pricing.canonical_product(product)
    if key in pricing.ANNUAL_PRODUCTS:
        return 12
    if key in ("operational", "business", pricing.MAIL_ASSISTANT_PRODUCT) or pricing.is_suite_product(key) or pricing.is_compass_product(key) or pricing.is_drive_storage_product(key):
        return 1
    if pricing.is_mail_product(key):
        return 12
    return None


def _plan_family(product: str) -> str:
    """Moving between Operational and Business continues the same plan, and so
    does a Suite team that changes size."""
    key = pricing.canonical_product(product)
    if pricing.is_suite_product(key):
        return "suite"
    if pricing.is_compass_product(key):
        return "compass"
    if pricing.is_drive_storage_product(key):
        return "drive_storage"
    return key if pricing.is_mail_product(key) else "operating_plan"


def _percent(amount: Decimal, percent: int, places: str) -> Decimal:
    return (amount * percent / 100).quantize(Decimal(places), rounding=ROUND_HALF_UP)


def _empty() -> Dict[str, Any]:
    return {"new_customers": 0, "sales_usd": Decimal(0), "commission_usd": Decimal(0), "commission_idr": 0}


def compute(orders: Iterable[Order]) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """
    Commission per company and month: {company: {month: {tier, totals, affiliates}}}.

    `orders` must hold every settled order of each customer involved, not only the
    ones with a code: that is how renewals are found, and how a customer Aivory
    already had is told apart from a new one.
    """
    by_customer: Dict[str, List[Order]] = defaultdict(list)
    for order in orders:
        by_customer[order.user_id].append(order)

    owned = []
    joined: Dict[tuple, int] = defaultdict(int)
    for history in by_customer.values():
        history.sort(key=lambda o: (o.paid_at, o.order_id))
        first = history[0]
        paid = [o for o in history if o.amount_usd > 0 and not o.product.startswith("enterprise")]
        if first.company and paid:
            owned.append((first, paid))
            joined[(first.company, month_of(paid[0].paid_at))] += 1

    out: Dict[str, Dict[str, Dict[str, Any]]] = defaultdict(dict)

    def month_row(company: str, month: str) -> Dict[str, Any]:
        if month not in out[company]:
            out[company][month] = {
                **_empty(), "tier": tier_for(joined[(company, month)]), "affiliates": {},
            }
        return out[company][month]

    for first, paid in owned:
        company = first.company
        cap = tier_for(joined[(company, month_of(paid[0].paid_at))]).recurring_months
        covered: Dict[str, int] = defaultdict(int)
        for order in paid:
            row = month_row(company, month_of(order.paid_at))
            months = plan_months(order.product)
            if months is None:
                if order.company != company:
                    row["new_customers"] += order is paid[0]
                    continue
                percent = row["tier"].one_time_percent
                affiliate_id = order.affiliate_id
            else:
                family = _plan_family(order.product)
                already, covered[family] = covered[family], covered[family] + months
                if already >= cap:
                    continue
                percent = row["tier"].recurring_percent
                affiliate_id = first.affiliate_id

            usd = _percent(order.amount_usd, percent, "0.01")
            idr = int(_percent(Decimal(order.amount_idr), percent, "1"))
            for target in (row, row["affiliates"].setdefault(affiliate_id, _empty())):
                target["sales_usd"] += order.amount_usd
                target["commission_usd"] += usd
                target["commission_idr"] += idr
                target["new_customers"] += order is paid[0]
    # Months where a customer only made payments that earn nothing.
    return {
        company: {m: row for m, row in months.items() if row["affiliates"] or row["new_customers"]}
        for company, months in out.items()
    }


def tiers_public() -> List[Dict[str, Any]]:
    return [
        {
            "name": t.name, "min_customers": t.min_customers,
            "one_time_percent": t.one_time_percent, "recurring_percent": t.recurring_percent,
            "recurring_months": t.recurring_months,
        }
        for t in TIERS
    ]

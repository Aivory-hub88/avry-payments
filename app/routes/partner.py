"""
Distributor affiliate programme.

`/partner/admin/*` is for Aivory admins. Everything else under `/partner` is for
distributor logins (distributor_repo, not Aivory accounts), scoped to their company.
Aivory superadmins may use it too, naming the distributor with `partner_id`.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import AwareDatetime, BaseModel, Field, field_validator

from app.auth import _account_type, _extract_token, caller_user_id, require_admin, require_auth
from app.database import commission_repo, distributor_repo, partner_repo
from app.database.partner_repo import PIN_LENGTH, PartnerError
from app.services import commission, distributor_passkeys, pricing, promo

logger = logging.getLogger(__name__)

_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")

router = APIRouter(prefix="/api/v1/payments/partner", tags=["partner"])


def _http(e: PartnerError) -> HTTPException:
    return HTTPException(status_code=e.status, detail={"error": e.message, "reason": e.reason})


async def partner_caller(authorization: Optional[str] = Header(None)) -> dict:
    """A distributor session, or an Aivory token for the superadmin check below."""
    token = _extract_token(authorization) or ""
    if token.startswith(distributor_repo.TOKEN_PREFIX):
        account = distributor_repo.session_account(token)
        if not account:
            raise HTTPException(status_code=401, detail="Your session has ended")
        return {"distributor": account}
    return await require_auth(authorization)


async def require_partner(
    partner_id: Optional[str] = Query(None, max_length=128),
    caller: dict = Depends(partner_caller),
) -> dict:
    """
    The distributor being acted for. A distributor login is always its own
    company, whatever `partner_id` says; only an Aivory superadmin, checked
    against the account record and not the token, gets to choose one.
    """
    if "distributor" in caller:
        return caller["distributor"]
    admin = partner_repo.superadmin_account(caller_user_id(caller))
    if not admin:
        raise HTTPException(status_code=403, detail="Distributor partner access required")
    company = distributor_repo.company(partner_id)
    if not company:
        raise HTTPException(status_code=404, detail="Distributor not found")
    return {**company, "email": admin["email"], "actor_id": admin["id"]}


async def require_superadmin(admin: dict = Depends(require_admin)) -> dict:
    if _account_type(admin) != "superadmin":
        raise HTTPException(status_code=403, detail="Only superadmins can manage distributor logins")
    return admin


# ── Signing in ───────────────────────────────────────────────────────────────

class SignIn(BaseModel):
    email: str = Field(..., max_length=200)
    password: str = Field(..., max_length=200)


@router.post("/auth/login")
def sign_in(req: SignIn):  # not async: hashing runs in a worker thread
    try:
        return {"success": True, "token": distributor_repo.sign_in(req.email, req.password)}
    except PartnerError as e:
        raise _http(e)


class PasskeyAnswer(BaseModel):
    challenge_token: str = Field(..., max_length=2000)
    credential: Dict[str, Any]


async def require_distributor(caller: dict = Depends(partner_caller)) -> dict:
    """A distributor's own login; Aivory accounts keep their passkeys in avry-backend."""
    if "distributor" not in caller:
        raise HTTPException(status_code=403, detail="Distributor login required")
    return caller["distributor"]


@router.post("/auth/passkey/login")
def passkey_sign_in(req: PasskeyAnswer):
    try:
        return {"success": True, "token": distributor_passkeys.sign_in(req.challenge_token, req.credential)}
    except PartnerError as e:
        raise _http(e)


@router.post("/auth/passkey/register/options")
def passkey_options(account: dict = Depends(require_distributor)):
    try:
        return distributor_passkeys.registration_options(account)
    except PartnerError as e:
        raise _http(e)


@router.post("/auth/passkey/register/verify")
def passkey_register(req: PasskeyAnswer, account: dict = Depends(require_distributor)):
    try:
        distributor_passkeys.register(account, req.challenge_token, req.credential)
    except PartnerError as e:
        raise _http(e)
    return {"success": True}


@router.post("/auth/logout")
def sign_out(authorization: Optional[str] = Header(None)):
    token = _extract_token(authorization) or ""
    if token.startswith(distributor_repo.TOKEN_PREFIX):
        distributor_repo.sign_out(token)
    return {"success": True}


# ── Admin ────────────────────────────────────────────────────────────────────

class PinRequest(BaseModel):
    partner_id: str = Field(..., max_length=128)
    discount_type: str
    discount_value: float = Field(..., gt=0)
    products: Optional[List[str]] = None
    max_affiliates: int = Field(..., ge=1, le=1000)
    max_customers: Optional[int] = Field(None, ge=1, description="Per code; blank = unlimited")
    expires_at: Optional[AwareDatetime] = Field(None, description="Last moment the PIN creates codes")
    code_expires_at: Optional[AwareDatetime] = Field(None, description="Expiry of codes it creates")

    @field_validator("discount_type")
    @classmethod
    def _type(cls, v: str) -> str:
        if v not in ("percent", "fixed_usd"):
            raise ValueError("discount_type must be 'percent' or 'fixed_usd'")
        return v


class RevokeRequest(BaseModel):
    deactivate_codes: bool = False


class LoginRequest(BaseModel):
    company_name: str = Field(..., max_length=120)
    email: str = Field(..., max_length=200)


class LoginUpdate(BaseModel):
    is_active: bool


@router.get("/admin/distributors")
async def list_distributors(_admin: dict = Depends(require_admin)):
    return {
        "success": True,
        "distributors": distributor_repo.companies(),
        "logins": distributor_repo.logins(),
    }


@router.post("/admin/distributors/logins")
def create_login(req: LoginRequest, admin: dict = Depends(require_superadmin)):
    """Create a login for partner.aivory.uk. The password is returned here and never again."""
    company, email = _clean(req.company_name), (_clean(req.email) or "").lower()
    if not company:
        raise HTTPException(400, "A company name is required")
    if not _EMAIL.fullmatch(email):
        raise HTTPException(400, "A valid email is required")
    try:
        login = distributor_repo.create_login(company, email, admin.get("email"))
    except PartnerError as e:
        raise _http(e)
    logger.info("Distributor login %s created by %s", login["id"], caller_user_id(admin))
    return {"success": True, "login": login}


@router.post("/admin/distributors/logins/{login_id}/password")
def reset_login_password(login_id: str, admin: dict = Depends(require_superadmin)):
    try:
        login = distributor_repo.new_password(login_id)
    except PartnerError as e:
        raise _http(e)
    logger.info("Distributor login %s given a new password by %s", login_id, caller_user_id(admin))
    return {"success": True, "login": login}


@router.patch("/admin/distributors/logins/{login_id}")
def update_login(login_id: str, req: LoginUpdate, admin: dict = Depends(require_superadmin)):
    try:
        distributor_repo.set_active(login_id, req.is_active)
    except PartnerError as e:
        raise _http(e)
    logger.info("Distributor login %s active=%s by %s", login_id, req.is_active, caller_user_id(admin))
    return {"success": True}


@router.post("/admin/pins")
async def create_pin(req: PinRequest, admin: dict = Depends(require_admin)):
    """Issue a PIN for a distributor. The PIN is returned here and never again."""
    if req.discount_type == "percent" and req.discount_value > promo.MAX_PERCENT:
        raise HTTPException(400, f"A percentage discount can be at most {promo.MAX_PERCENT}%")
    for p in req.products or []:
        if p.startswith("wallet_topup") or not (pricing.is_sellable(p) or p.endswith("_")):
            raise HTTPException(400, f"Unknown product: {p}")
    now = datetime.now(timezone.utc)
    for value in (req.expires_at, req.code_expires_at):
        if value and value <= now:
            raise HTTPException(400, "Expiry dates must be in the future")
    account = distributor_repo.company(req.partner_id)
    if not account:
        raise HTTPException(404, "That distributor does not exist")

    rules = req.model_dump(exclude={"partner_id"})
    rules["discount_value"] = round(req.discount_value, 2)
    rules["products"] = req.products or None
    pin = partner_repo.create_pin(
        account["company_name"], account["id"], rules,
        caller_user_id(admin), admin.get("email"),
    )
    logger.info("Partner PIN %s issued for %s by %s", pin["id"], account["company_name"], caller_user_id(admin))
    return {"success": True, "pin": pin}


@router.get("/admin/pins")
async def list_pins(_admin: dict = Depends(require_admin)):
    return {"success": True, "pins": partner_repo.list_pins()}


@router.get("/admin/affiliates")
async def list_all_affiliates(_admin: dict = Depends(require_admin)):
    """Every distributor's affiliates, with contacts, code and results."""
    return {"success": True, "affiliates": partner_repo.affiliates(None)}


class PayoutRequest(BaseModel):
    company_name: str = Field(..., min_length=1, max_length=200)
    month: str = Field(..., pattern=r"^\d{4}-\d{2}$")


class NewPayout(PayoutRequest):
    amount_usd: float = Field(..., gt=0, description="The amount shown to the admin")
    note: Optional[str] = Field(None, max_length=300)


@router.get("/admin/commission")
async def all_commission(_admin: dict = Depends(require_admin)):
    """Every distributor's commission by month, and what has been paid out."""
    return {
        "success": True,
        "tiers": commission.tiers_public(),
        "distributors": commission_repo.statements(),
    }


@router.post("/admin/commission/payouts")
async def record_payout(req: NewPayout, admin: dict = Depends(require_admin)):
    """Mark a finished month as paid. Records the transfer; it does not move money."""
    try:
        payout = commission_repo.record_payout(
            req.company_name, req.month, req.amount_usd, _clean(req.note),
            caller_user_id(admin), admin.get("email"),
        )
    except PartnerError as e:
        raise _http(e)
    logger.info("Commission %s for %s marked paid by %s", req.month, req.company_name, caller_user_id(admin))
    return {"success": True, "payout": payout}


@router.post("/admin/commission/payouts/undo")
async def undo_payout(req: PayoutRequest, admin: dict = Depends(require_admin)):
    try:
        commission_repo.delete_payout(req.company_name, req.month)
    except PartnerError as e:
        raise _http(e)
    logger.info("Commission %s for %s unmarked by %s", req.month, req.company_name, caller_user_id(admin))
    return {"success": True}


@router.post("/admin/pins/{pin_id}/revoke")
async def revoke_pin(pin_id: str, req: RevokeRequest, admin: dict = Depends(require_admin)):
    try:
        deactivated = partner_repo.revoke_pin(pin_id, req.deactivate_codes)
    except PartnerError as e:
        raise _http(e)
    logger.info("Partner PIN %s revoked by %s (%d codes off)", pin_id, caller_user_id(admin), deactivated)
    return {"success": True, "deactivated_codes": deactivated}


# ── Partner ──────────────────────────────────────────────────────────────────

def _clean(value: Optional[str]) -> Optional[str]:
    return " ".join((value or "").split()) or None


def _contact(fields: dict) -> dict:
    """Tidy whichever contact fields are given. None of them may be left empty."""
    out = {k: _clean(v) for k, v in fields.items()}
    # The code is built from these letters, so both names must supply them.
    if "first_name" in out and not promo.affiliate_initials(out["first_name"], "xx"):
        raise HTTPException(400, "A first name in Latin letters is required")
    if "last_name" in out and not promo.affiliate_initials("x", out["last_name"]):
        raise HTTPException(400, "A last name of at least 2 Latin letters is required")
    if "email" in out and not _EMAIL.fullmatch(out["email"] or ""):
        raise HTTPException(400, "A valid email is required")
    if "phone" in out and not 8 <= len(re.sub(r"\D", "", out["phone"] or "")) <= 15:
        raise HTTPException(400, "A valid phone number is required")
    return out


class AffiliateRequest(BaseModel):
    pin: str = Field(..., pattern=rf"^\d{{{PIN_LENGTH}}}$")
    first_name: str = Field(..., max_length=60)
    last_name: str = Field(..., max_length=60)
    email: str = Field(..., max_length=200)
    phone: str = Field(..., max_length=40)


class AffiliateUpdate(BaseModel):
    first_name: Optional[str] = Field(None, max_length=60)
    last_name: Optional[str] = Field(None, max_length=60)
    email: Optional[str] = Field(None, max_length=200)
    phone: Optional[str] = Field(None, max_length=40)
    active: Optional[bool] = None


@router.get("/me")
async def me(caller: dict = Depends(partner_caller)):
    """Who is signed in, and which distributors they may open."""
    if "distributor" in caller:
        own = {k: caller["distributor"][k] for k in ("id", "company_name")}
        return {"success": True, "superadmin": False, "distributors": [own]}
    if partner_repo.superadmin_account(caller_user_id(caller)):
        return {"success": True, "superadmin": True, "distributors": distributor_repo.companies()}
    raise HTTPException(status_code=403, detail="Distributor partner access required")


@router.get("/overview")
async def overview(account: dict = Depends(require_partner)):
    company = account["company_name"]
    rows = partner_repo.affiliates(company)
    pin = partner_repo.live_pin(company)
    if pin:
        # What the distributor needs to know about its permission, not the record.
        pin = {k: pin[k] for k in (
            "discount_type", "discount_value", "products", "max_affiliates",
            "used_affiliates", "max_customers", "expires_at", "code_expires_at", "locked_until",
        )}
    applied = sum(r["applied_users"] for r in rows)
    paid = sum(r["paid_users"] for r in rows)
    return {
        "success": True,
        "company_name": company,
        "pin": pin,
        "totals": {
            "affiliates": len(rows),
            "active_affiliates": sum(1 for r in rows if r["active"]),
            "applied_users": applied,
            "checkout_users": sum(r["checkout_users"] for r in rows),
            "paid_users": paid,
            "revenue_usd": round(sum(r["revenue_usd"] for r in rows), 2),
            "conversion_rate": round(paid / applied, 4) if applied else 0.0,
        },
        "affiliates": rows,
    }


@router.get("/commission")
async def own_commission(account: dict = Depends(require_partner)):
    """The distributor's commission by month, split by affiliate."""
    months = commission_repo.statements(account["company_name"])[0]["months"]
    for m in months:
        if m["payout"]:  # which Aivory admin paid it, and their note, stay internal
            m["payout"] = {k: m["payout"][k] for k in ("amount_usd", "amount_idr", "paid_at")}
    return {"success": True, "tiers": commission.tiers_public(), "months": months}


@router.post("/affiliates")
async def create_affiliate(req: AffiliateRequest, account: dict = Depends(require_partner)):
    contact = _contact(req.model_dump(exclude={"pin"}))
    try:
        pin_id = partner_repo.check_pin(account["company_name"], req.pin)
        affiliate_id = partner_repo.create_affiliate(
            pin_id, account, **contact
        )
    except PartnerError as e:
        raise _http(e)
    row = next(r for r in partner_repo.affiliates(account["company_name"]) if r["id"] == affiliate_id)
    logger.info(
        "Affiliate %s created for partner %s by %s",
        affiliate_id, account["id"], account.get("actor_id") or account["id"],
    )
    return {"success": True, "affiliate": row}


@router.patch("/affiliates/{affiliate_id}")
async def update_affiliate(
    affiliate_id: str, req: AffiliateUpdate, account: dict = Depends(require_partner)
):
    fields = {k: getattr(req, k) for k in req.model_fields_set}
    fields.update(_contact({k: v for k, v in fields.items() if k != "active"}))
    try:
        partner_repo.update_affiliate(
            account["company_name"], affiliate_id, fields, by_aivory="actor_id" in account
        )
    except PartnerError as e:
        raise _http(e)
    return {"success": True}


@router.get("/affiliates/{affiliate_id}/leads")
async def affiliate_leads(affiliate_id: str, account: dict = Depends(require_partner)):
    try:
        leads = partner_repo.affiliate_leads(account["company_name"], affiliate_id)
    except PartnerError as e:
        raise _http(e)
    return {"success": True, "leads": leads}

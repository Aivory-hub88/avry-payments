"""
Distributor affiliate programme against a real Postgres.

Skipped unless PROMO_TEST_DATABASE_URL points at a throwaway database: tables
are created there and truncated.
"""
import hashlib
import os

import pytest

DB = os.getenv("PROMO_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB, reason="PROMO_TEST_DATABASE_URL not set")

API = "/api/v1/payments/partner"
ADMIN = {"user_id": "adm", "email": "ops@aivory.id", "account_type": "superadmin"}
COMPANY = {"p1": "PT Nusantara", "p2": "pt nusantara", "p3": "PT Jaya"}
SESSIONS = {}
CONTACT = {"email": "budi@example.com", "phone": "+62 812-0000-1111"}


@pytest.fixture()
def db(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", DB)
    from app.database import pg

    with pg.cursor() as cur:
        cur.execute("CREATE SCHEMA IF NOT EXISTS identity")
        cur.execute(
            "CREATE TABLE IF NOT EXISTS identity.users (id TEXT PRIMARY KEY, email TEXT, "
            "account_type TEXT, company_name TEXT, is_active BOOLEAN DEFAULT true)"
        )
        cur.execute(
            "TRUNCATE billing.partner_affiliates, billing.partner_pins, billing.promo_codes, "
            "billing.promo_code_events, billing.payment_orders, identity.users, "
            "billing.distributor_logins CASCADE"
        )
        cur.execute(
            "INSERT INTO identity.users (id, email, account_type, company_name) VALUES "
            "('d1','a@nusa.id','partner','PT Nusantara'), "
            "('u1','free@x.id','free',NULL), "
            "('adm','ops@aivory.id','superadmin',NULL), "
            "('adm2','staff@aivory.id','admin',NULL)"
        )
    from app.database import distributor_repo

    SESSIONS.clear()
    for login, email in (("p1", "a@nusa.id"), ("p2", "b@nusa.id"), ("p3", "c@jaya.id")):
        made = distributor_repo.create_login(COMPANY[login], email, "ops@aivory.id")
        SESSIONS[login] = distributor_repo.sign_in(email, made["password"])
    return pg


def _cid(login):
    """The id of the company behind a test login."""
    return "dc_" + hashlib.md5(COMPANY[login].lower().encode()).hexdigest()


def _client(caller, token="aivory-token"):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.auth import require_auth
    from app.routes import partner as partner_routes
    from app.routes.partner import router
    from app.routes.promo import router as promo_router

    app = FastAPI()
    app.include_router(router)
    app.include_router(promo_router)
    if caller:  # stands in for verifying an Aivory JWT
        app.dependency_overrides[require_auth] = lambda: caller
        app.dependency_overrides[partner_routes.partner_caller] = lambda: caller
    return TestClient(app, headers={"Authorization": f"Bearer {token}"})


def _partner(login):
    """A signed-in distributor, or for any other id an ordinary Aivory account."""
    if login in SESSIONS:
        return _client(None, SESSIONS[login])
    return _client({"user_id": login, "account_type": "partner"})


def _pin(login="p1", **over):
    body = {"partner_id": _cid(login), "discount_type": "percent", "discount_value": 15,
            "max_affiliates": 2, **over}
    r = _client(ADMIN).post(f"{API}/admin/pins", json=body)
    assert r.status_code == 200, r.text
    return r.json()["pin"]


def _create(client, pin, name="Budi Santoso"):
    first, _, last = name.partition(" ")
    return client.post(f"{API}/affiliates", json={
        "pin": pin, "first_name": first, "last_name": last or "Dewi", **CONTACT})


def _wrong(pin):
    return "000000" if pin != "000000" else "111111"


def test_only_partners_and_admins_get_in(db):
    # A user dashboard partner account is not a distributor login.
    assert _partner("d1").get(f"{API}/overview").status_code == 403
    assert _partner("u1").get(f"{API}/overview").status_code == 403
    assert _partner("p1").get(f"{API}/admin/pins").status_code == 401
    r = _client(ADMIN).post(f"{API}/admin/pins", json={
        "partner_id": "u1", "discount_type": "percent", "discount_value": 5, "max_affiliates": 1})
    assert r.status_code == 404


def test_pin_gates_creation_fixes_the_rules_and_caps_the_count(db):
    pin = _pin()
    partner = _partner("p1")
    assert _create(partner, _wrong(pin["pin"])).json()["detail"]["reason"] == "wrong_pin"

    first = _create(partner, pin["pin"]).json()["affiliate"]
    assert first["code"].startswith("BSO-") and first["active"]
    from app.database import promo_repo

    code = promo_repo.get(first["code"])
    assert (code["discount_type"], code["discount_value"], code["per_user_limit"]) == ("percent", 15.0, 1)
    assert code["affiliate_company"] == "PT Nusantara" and code["affiliate_partner_id"] == _cid("p1")

    # A second login of the same company shares the PIN, list and quota.
    assert _create(_partner("p2"), pin["pin"], "Sari").status_code == 200
    r = _create(partner, pin["pin"], "Third")
    assert r.status_code == 409 and r.json()["detail"]["reason"] == "quota_reached"

    view = _partner("p2").get(f"{API}/overview").json()
    assert view["totals"]["affiliates"] == 2 and view["pin"]["used_affiliates"] == 2
    assert "pin_hash" not in view["pin"]

    # Another distributor sees none of it and cannot use the PIN.
    other = _partner("p3")
    assert other.get(f"{API}/overview").json()["affiliates"] == []
    assert _create(other, pin["pin"]).json()["detail"]["reason"] == "no_pin"
    assert other.get(f"{API}/affiliates/{first['id']}/leads").status_code == 404
    assert other.patch(f"{API}/affiliates/{first['id']}", json={"active": False}).status_code == 404


def test_wrong_pins_lock_and_a_new_pin_replaces_the_old(db):
    pin = _pin()
    partner = _partner("p1")
    codes = [_create(partner, _wrong(pin["pin"])).status_code for _ in range(5)]
    assert codes == [403, 403, 403, 403, 429]
    assert _create(partner, pin["pin"]).status_code == 429

    fresh = _pin()
    assert _create(partner, fresh["pin"]).status_code == 200
    listed = _client(ADMIN).get(f"{API}/admin/pins").json()["pins"]
    assert [bool(p["revoked_at"]) for p in listed] == [False, True]
    assert all("pin" not in p and "pin_hash" not in p for p in listed)


def test_conversions_follow_the_affiliate_across_a_regenerated_code(db):
    pin = _pin()
    partner = _partner("p1")
    aff = _create(partner, pin["pin"]).json()["affiliate"]
    from app.database import promo_repo

    promo_repo.record_apply(aff["code"], "c1", "customer@x.id", "business", True, None)
    r = _client(ADMIN).post(f"/api/v1/payments/promo/admin/{aff['code']}/regenerate", json={})
    new_code = r.json()["code"]
    assert new_code.split("-")[0] == aff["code"].split("-")[0]  # still the affiliate's initials
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO billing.payment_orders (order_id, payment_id, user_id, product, "
            "amount_usd, status, customer_email, promo_code) "
            "VALUES ('o1','y1','c2','business',84,'paid','buyer@x.id',%s)",
            (new_code,),
        )
    (row,) = partner.get(f"{API}/overview").json()["affiliates"]
    assert row["code"] == new_code
    assert (row["applied_users"], row["paid_users"], row["revenue_usd"]) == (2, 1, 84.0)

    leads = partner.get(f"{API}/affiliates/{aff['id']}/leads").json()["leads"]
    assert [(l["email"], l["stage"]) for l in leads] == [
        ("bu***@x.id", "paid"), ("cu***@x.id", "applied")]


def test_partner_cannot_undo_an_admin_switch_off(db):
    pin = _pin()
    partner = _partner("p1")
    url = f"{API}/affiliates/{_create(partner, pin['pin']).json()['affiliate']['id']}"

    assert partner.patch(url, json={"active": False}).status_code == 200
    assert partner.patch(url, json={"active": True}).status_code == 200

    r = _client(ADMIN).post(f"{API}/admin/pins/{pin['id']}/revoke", json={"deactivate_codes": True})
    assert r.json()["deactivated_codes"] == 1
    r = partner.patch(url, json={"active": True})
    assert r.status_code == 409 and r.json()["detail"]["reason"] == "disabled_by_aivory"
    assert _create(partner, pin["pin"]).json()["detail"]["reason"] == "no_pin"


def test_superadmin_opens_any_distributor_and_nobody_else_can_choose(db):
    pin = _pin()
    partner, boss = _partner("p1"), _client(ADMIN)

    me = boss.get(f"{API}/me").json()
    assert me["superadmin"] is True
    assert [d["company_name"].lower() for d in me["distributors"]] == ["pt jaya", "pt nusantara"]
    assert boss.get(f"{API}/overview").status_code == 404  # must say which one

    # The PIN is still required, and the code records who really created it.
    url = f"{API}/affiliates?partner_id={_cid('p1')}"
    assert boss.post(url, json={"pin": _wrong(pin["pin"]), "first_name": "Budi", "last_name": "Santoso", **CONTACT}).status_code == 403
    aff = boss.post(url, json={"pin": pin["pin"], "first_name": "Budi", "last_name": "Santoso", **CONTACT}).json()["affiliate"]
    from app.database import promo_repo

    code = promo_repo.get(aff["code"])
    assert (code["created_by"], code["created_by_email"]) == ("adm", "ops@aivory.id")
    assert code["affiliate_partner_id"] == _cid("p1")
    assert boss.get(f"{API}/overview?partner_id={_cid('p3')}").json()["affiliates"] == []

    # Switched off by Aivory: only Aivory can switch it back on.
    one = f"{API}/affiliates/{aff['id']}"
    assert boss.patch(f"{one}?partner_id={_cid('p1')}", json={"active": False}).status_code == 200
    assert partner.patch(one, json={"active": True}).status_code == 409
    assert boss.patch(f"{one}?partner_id={_cid('p1')}", json={"active": True}).status_code == 200

    # A partner naming another distributor still gets only its own.
    assert _partner("p3").get(f"{API}/overview?partner_id={_cid('p1')}").json()["company_name"] == "PT Jaya"
    assert _partner("p3").get(f"{API}/me").json()["superadmin"] is False

    # Plain admins, and a token merely claiming superadmin, are refused.
    for uid in ("adm2", "u1", "internal-service"):
        c = _client({"user_id": uid, "account_type": "superadmin"})
        assert c.get(f"{API}/me").status_code == 403
        assert c.get(f"{API}/overview?partner_id={_cid('p1')}").status_code == 403


def test_contact_details_are_required(db):
    pin, partner = _pin()["pin"], _partner("p1")
    url, ok = f"{API}/affiliates", {"pin": pin, "first_name": "Budi", "last_name": "Santoso", **CONTACT}
    for bad in ({"email": None}, {"email": " "}, {"email": "budi"}, {"phone": None},
                {"phone": ""}, {"phone": "12-34"}, {"first_name": " "},
                {"last_name": " "}, {"last_name": "S"}, {"last_name": "李明"}):
        assert partner.post(url, json={**ok, **bad}).status_code in (400, 422), bad
    for field in ("first_name", "last_name", "email", "phone"):
        assert partner.post(url, json={k: v for k, v in ok.items() if k != field}).status_code == 422
    assert partner.get(f"{API}/overview").json()["affiliates"] == []

    aff = partner.post(url, json=ok).json()["affiliate"]
    assert (aff["email"], aff["phone"]) == (CONTACT["email"], CONTACT["phone"])
    one = f"{url}/{aff['id']}"
    assert partner.patch(one, json={"phone": ""}).status_code == 400
    assert partner.patch(one, json={"email": None}).status_code == 400
    # Switching a code off says nothing about contacts, so it still works alone.
    assert partner.patch(one, json={"active": False}).status_code == 200
    assert partner.patch(one, json={"phone": "0813 0000 2222"}).status_code == 200


def test_renaming_keeps_the_code(db):
    from app.database import promo_repo

    partner = _partner("p1")
    aff = _create(partner, _pin()["pin"]).json()["affiliate"]
    assert (aff["name"], aff["first_name"], aff["last_name"]) == ("Budi Santoso", "Budi", "Santoso")
    one = f"{API}/affiliates/{aff['id']}"
    assert partner.patch(one, json={"last_name": ""}).status_code == 400
    assert partner.patch(one, json={"last_name": "Wijaya"}).status_code == 200
    row = partner.get(f"{API}/overview").json()["affiliates"][0]
    assert (row["name"], row["code"]) == ("Budi Wijaya", aff["code"])
    assert promo_repo.get(aff["code"])["affiliate_name"] == "Budi Wijaya"


def test_admins_see_every_distributors_affiliates(db):
    one, two = _partner("p1"), _partner("p3")
    assert _create(one, _pin()["pin"]).status_code == 200
    assert _create(two, _pin("p3")["pin"], "Sari Dewi").status_code == 200

    rows = _client(ADMIN).get(f"{API}/admin/affiliates").json()["affiliates"]
    assert {(r["company_name"], r["name"]) for r in rows} == {
        ("PT Nusantara", "Budi Santoso"), ("PT Jaya", "Sari Dewi")}
    assert all(r["email"] == CONTACT["email"] and r["phone"] == CONTACT["phone"] for r in rows)

    # A distributor gets neither the full list nor anyone else's rows.
    assert one.get(f"{API}/admin/affiliates").status_code == 401
    assert [r["name"] for r in one.get(f"{API}/overview").json()["affiliates"]] == ["Budi Santoso"]


# ── Commission ───────────────────────────────────────────────────────────────

def _order(db, order_id, user, amount, code=None, months_ago=0, product="full_stack", **over):
    row = {"status": "paid", "is_mock": False, "refunded_idr": 0, **over}
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO billing.payment_orders (order_id, payment_id, user_id, product, amount_usd, "
            "amount_idr, promo_code, status, is_mock, refunded_idr, granted_at) VALUES "
            "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, CASE WHEN %s = 'paid' THEN "
            "date_trunc('month', now() AT TIME ZONE 'Asia/Jakarta') AT TIME ZONE 'UTC' + interval '10 days' - make_interval(months => %s) END)",
            (order_id, f"p-{order_id}", user, product, amount, int(amount * 16000), code,
             row["status"], row["is_mock"], row["refunded_idr"], row["status"], months_ago),
        )


@pytest.fixture()
def codes(db):
    with db.cursor() as cur:
        cur.execute("TRUNCATE billing.partner_payouts")
    nusa = _create(_partner("p1"), _pin()["pin"]).json()["affiliate"]
    jaya = _create(_partner("p3"), _pin("p3")["pin"], "Citra Lestari").json()["affiliate"]
    return nusa["code"], jaya["code"]


def _month(client, back=0):
    return client.get(f"{API}/commission").json()["months"][back]


def test_commission_is_scoped_and_ignores_money_not_received(db, codes):
    nusa, jaya = codes
    _order(db, "a", "c1", 100, nusa, 1)
    _order(db, "b", "c2", 100, nusa, 1, refunded_idr=1600000)
    _order(db, "c", "c3", 100, nusa, 1, refunded_idr=400000)
    _order(db, "d", "c4", 100, nusa, 1, is_mock=True)
    _order(db, "e", "c5", 100, nusa, 1, status="pending")
    _order(db, "f", "c6", 300, jaya, 1)

    months = _partner("p1").get(f"{API}/commission").json()["months"]
    assert [m["closed"] for m in months] == [False, True]
    assert months[0]["commission_usd"] == 0
    last = months[1]
    assert (last["tier"], last["new_customers"]) == ("Starter", 2)
    assert (last["sales_usd"], last["commission_usd"], last["commission_idr"]) == (175.0, 17.5, 280000)
    assert [a["name"] for a in last["affiliates"]] == ["Budi Santoso"]
    # Another login of the same company sees the same; another company does not.
    assert _month(_partner("p2"), 1) == last
    assert _month(_partner("p3"), 1)["commission_usd"] == 30.0
    assert _partner("u1").get(f"{API}/commission").status_code == 403
    assert _partner("p1").get(f"{API}/admin/commission").status_code == 401


def test_payout_is_recorded_once_at_the_amount_shown(db, codes):
    nusa, _ = codes
    _order(db, "a", "c1", 100, nusa, 1)
    _order(db, "b", "c2", 100, nusa, 0)
    admin = _client(ADMIN)
    rows = {d["company_name"]: d["months"] for d in admin.get(f"{API}/admin/commission").json()["distributors"]}
    this, last = rows["PT Nusantara"]

    def pay(month, amount, who=admin):
        return who.post(f"{API}/admin/commission/payouts", json={
            "company_name": "pt nusantara", "month": month, "amount_usd": amount, "note": "BCA 123"})

    assert pay(last["month"], 10, _partner("p1")).status_code == 401
    assert pay(this["month"], 10).json()["detail"]["reason"] == "month_open"
    assert pay(last["month"], 11).json()["detail"]["reason"] == "amount_changed"
    assert pay("2020-01", 10).json()["detail"]["reason"] == "nothing_due"
    assert pay(last["month"], 10).status_code == 200
    assert pay(last["month"], 10).json()["detail"]["reason"] == "already_paid"

    seen = _month(_partner("p1"), 1)["payout"]
    assert seen["amount_usd"] == 10.0 and "note" not in seen and "paid_by_email" not in seen
    # A refund after the payout changes what was earned, not what was paid.
    with db.cursor() as cur:
        cur.execute("UPDATE billing.payment_orders SET refunded_idr = amount_idr WHERE order_id = 'a'")
    late = _month(_partner("p1"), 1)
    assert late["commission_usd"] == 0 and late["payout"]["amount_usd"] == 10.0

    undo = {"company_name": "PT Nusantara", "month": last["month"]}
    assert admin.post(f"{API}/admin/commission/payouts/undo", json=undo).status_code == 200
    assert admin.post(f"{API}/admin/commission/payouts/undo", json=undo).status_code == 404


@pytest.mark.parametrize("state,amount,expected", [
    ("refund", "160000.00", 160000), ("partial_refund", "40000.00", 40000),
    ("chargeback", None, 160000), ("partial_chargeback", None, 160000), ("settlement", None, 0),
])
def test_refund_notification_reaches_the_ledger(db, codes, monkeypatch, state, amount, expected):
    import asyncio

    from app.services.payment_gateway import midtrans_service as svc

    _order(db, "a", "c1", 10, codes[0], 1)

    async def status(order_id):
        return {"success": True, "transaction_status": state, "refund_amount": amount}

    monkeypatch.setattr(svc, "get_transaction_status", status)
    r = asyncio.run(svc.handle_webhook({"order_id": "a", "transaction_status": "refund"}))
    assert r["success"]
    with db.cursor() as cur:
        cur.execute("SELECT refunded_idr, status FROM billing.payment_orders WHERE order_id = 'a'")
        assert cur.fetchone() == (expected, "paid")


# ── Distributor logins ───────────────────────────────────────────────────────

def _sign_in(email, password):
    return _client(None).post(f"{API}/auth/login", json={"email": email, "password": password})


def test_distributor_login_lifecycle(db):
    admin = _client(ADMIN)
    url = f"{API}/admin/distributors/logins"
    # The email also belongs to a user dashboard account elsewhere; that is fine.
    login = admin.post(url, json={"company_name": " PT  JAYA ", "email": "U1@x.id"}).json()["login"]
    assert (login["company_name"], login["email"]) == ("PT Jaya", "u1@x.id")
    assert admin.post(url, json={"company_name": "PT Lain", "email": "u1@x.id"}).status_code == 409

    token = _sign_in("U1@X.id", login["password"]).json()["token"]
    mine = _client(None, token)
    assert mine.get(f"{API}/overview").json()["company_name"] == "PT Jaya"

    fresh = admin.post(f"{url}/{login['id']}/password").json()["login"]["password"]
    assert mine.get(f"{API}/overview").status_code == 401
    assert _sign_in("u1@x.id", login["password"]).status_code == 401
    mine = _client(None, _sign_in("u1@x.id", fresh).json()["token"])
    assert mine.get(f"{API}/me").status_code == 200

    assert admin.patch(f"{url}/{login['id']}", json={"is_active": False}).status_code == 200
    assert mine.get(f"{API}/me").status_code == 401
    assert _sign_in("u1@x.id", fresh).json()["detail"]["reason"] == "login_suspended"
    assert admin.patch(f"{url}/{login['id']}", json={"is_active": True}).status_code == 200
    mine = _client(None, _sign_in("u1@x.id", fresh).json()["token"])
    assert mine.post(f"{API}/auth/logout").status_code == 200
    assert mine.get(f"{API}/me").status_code == 401

    seen = admin.get(f"{API}/admin/distributors").json()
    assert [d["company_name"] for d in seen["distributors"]] == ["PT Jaya", "PT Nusantara"]
    assert "password" not in str(seen)


def test_wrong_passwords_lock_the_login(db):
    codes = [_sign_in("a@nusa.id", "nope").status_code for _ in range(6)]
    assert codes == [401] * 5 + [429]
    assert _sign_in("nobody@x.id", "nope").status_code == 401


def test_only_superadmins_manage_logins(db):
    url = f"{API}/admin/distributors/logins"
    body = {"company_name": "PT Baru", "email": "baru@x.id"}
    assert _client({"user_id": "adm2", "account_type": "admin"}).post(url, json=body).status_code == 403
    assert _partner("p1").post(url, json=body).status_code == 401


def test_a_distributor_session_is_no_aivory_token(db):
    from app.auth import verify_token

    assert verify_token(SESSIONS["p1"]) is None


def test_sale_emails_go_to_the_distributors_logins(db):
    from app.database import distributor_repo, promo_repo

    assert promo_repo.partner_emails(_cid("p1")) == ["a@nusa.id", "b@nusa.id"]
    first = next(l for l in distributor_repo.logins() if l["email"] == "a@nusa.id")
    distributor_repo.set_active(first["id"], False)
    assert promo_repo.partner_emails(_cid("p1")) == ["b@nusa.id"]


def test_passkey_lifecycle(db, monkeypatch):
    import time
    from types import SimpleNamespace

    import jwt

    from app import auth
    from app.database import distributor_repo
    from app.services import distributor_passkeys as passkeys

    monkeypatch.setattr(auth, "JWT_SECRET", "test-secret-test-secret-test-secret-00")
    # The signature maths is the library's; what matters here is what surrounds it.
    monkeypatch.setattr(passkeys, "verify_registration_response", lambda **k: SimpleNamespace(
        credential_id=b"cred-1", credential_public_key=b"key", sign_count=0))
    monkeypatch.setattr(passkeys, "verify_authentication_response", lambda **k: SimpleNamespace(new_sign_count=1))
    one, other = _partner("p1"), _partner("p2")
    register = f"{API}/auth/passkey/register"

    assert _client(ADMIN).post(f"{register}/options").status_code == 403  # not a distributor login
    made = one.post(f"{register}/options").json()
    assert auth.verify_token(made["challenge_token"]) is None  # never an access token
    answer = {"challenge_token": made["challenge_token"], "credential": {"id": "x"}}
    assert other.post(f"{register}/verify", json=answer).status_code == 400
    answer["challenge_token"] = one.post(f"{register}/options").json()["challenge_token"]
    assert one.post(f"{register}/verify", json=answer).status_code == 200
    assert one.post(f"{register}/verify", json=answer).status_code == 400  # used up

    def challenge(jti, **over):
        return jwt.encode({"type": "passkey_challenge", "purpose": "login", "jti": jti, "challenge": "YWJj",
                           "exp": int(time.time()) + 60, **over}, auth.JWT_SECRET, algorithm="HS256")

    def enter(token, credential="Y3JlZC0x"):
        return _client(None).post(f"{API}/auth/passkey/login",
                                  json={"challenge_token": token, "credential": {"id": credential}})

    assert enter(challenge("a"), "c29tZW9uZQ").status_code == 404
    ok = enter(challenge("a"))  # the unknown passkey above did not use the challenge up
    assert _client(None, ok.json()["token"]).get(f"{API}/overview").json()["company_name"] == "PT Nusantara"
    assert enter(challenge("a")).status_code == 400
    assert enter(challenge("b", purpose="register")).status_code == 400
    assert enter(challenge("c", type="access")).status_code == 400

    login = next(l for l in distributor_repo.logins() if l["email"] == "a@nusa.id")
    distributor_repo.set_active(login["id"], False)
    assert enter(challenge("d")).status_code == 403
    distributor_repo.set_active(login["id"], True)
    distributor_repo.new_password(login["id"])  # whoever had the login loses the passkey too
    assert enter(challenge("e")).status_code == 404

"""
Distributor logins for partner.aivory.uk.

These are not Aivory accounts. They live here, apart from avry-backend's
identity.users, so a distributor's password opens the partner dashboard and
nothing else, and the same person can hold a user dashboard account with the
same email and another password. A session is a random token only this service
knows, not a JWT, so no other service can mistake it for an Aivory sign-in.

A distributor is a company: all its logins share the PIN, affiliates and numbers.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from app.database import pg
from app.database.partner_repo import LOCK_MINUTES, MAX_FAILED_ATTEMPTS, PartnerError, _hash, _iso

TOKEN_PREFIX = "dst_"
SESSION_DAYS = 30
# Without characters that are easily misread: 0/O, 1/l/I.
_PASSWORD_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"
_PASSWORD_LENGTH = 16

_COMPANY_ID = "'dc_' || md5(lower(trim(company_name)))"
# A company exists once it has a login, a PIN or an affiliate.
_COMPANIES = f"""
    SELECT DISTINCT ON (lower(trim(company_name))) {_COMPANY_ID} AS id, trim(company_name) AS name
      FROM (
        SELECT company_name, created_at FROM billing.partner_pins
        UNION ALL SELECT company_name, created_at FROM billing.partner_affiliates
        UNION ALL SELECT company_name, created_at FROM billing.distributor_logins
      ) all_companies
     ORDER BY lower(trim(company_name)), created_at
"""


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _suspended() -> PartnerError:
    return PartnerError(403, "login_suspended", "This login is suspended. Contact the Aivory team.")


def _new_password() -> str:
    return "".join(secrets.choice(_PASSWORD_ALPHABET) for _ in range(_PASSWORD_LENGTH))


def companies() -> List[Dict[str, str]]:
    with pg.cursor(commit=False) as cur:
        cur.execute(_COMPANIES)
        return [{"id": r[0], "company_name": r[1]} for r in cur.fetchall()]


def company(company_id: Optional[str]) -> Optional[Dict[str, str]]:
    return next((c for c in companies() if c["id"] == company_id), None)


def logins() -> List[Dict[str, Any]]:
    with pg.cursor(commit=False) as cur:
        cur.execute(
            "SELECT id, company_name, email, is_active, last_login_at, created_at "
            "FROM billing.distributor_logins ORDER BY lower(company_name), created_at"
        )
        return [
            {
                "id": r[0], "company_name": r[1], "email": r[2], "is_active": r[3],
                "last_login_at": _iso(r[4]), "created_at": _iso(r[5]),
            }
            for r in cur.fetchall()
        ]


def create_login(company_name: str, email: str, created_by_email: Optional[str]) -> Dict[str, str]:
    """Create a login and return it with its password, which is shown this once."""
    # One spelling per company, so a second login joins it instead of standing apart.
    name = next(
        (c["company_name"] for c in companies() if c["company_name"].lower() == company_name.lower()),
        company_name,
    )
    password, salt = _new_password(), secrets.token_hex(16)
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO billing.distributor_logins "
            "(id, company_name, email, password_hash, password_salt, created_by_email) "
            "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id",
            (uuid.uuid4().hex, name, email.lower(), _hash(password, salt), salt, created_by_email),
        )
        r = cur.fetchone()
    if not r:
        raise PartnerError(409, "email_taken", "This email already has a distributor login.")
    return {"id": r[0], "company_name": name, "email": email.lower(), "password": password}


def new_password(login_id: str) -> Dict[str, str]:
    """Replace the password, lift any lockout, end every session and drop the passkeys."""
    password, salt = _new_password(), secrets.token_hex(16)
    with pg.cursor() as cur:
        cur.execute(
            "UPDATE billing.distributor_logins SET password_hash = %s, password_salt = %s, "
            "failed_attempts = 0, locked_until = NULL WHERE id = %s RETURNING company_name, email",
            (_hash(password, salt), salt, login_id),
        )
        r = cur.fetchone()
        if not r:
            raise PartnerError(404, "not_found", "Login not found")
        cur.execute("DELETE FROM billing.distributor_sessions WHERE login_id = %s", (login_id,))
        cur.execute("DELETE FROM billing.distributor_passkeys WHERE login_id = %s", (login_id,))
    return {"id": login_id, "company_name": r[0], "email": r[1], "password": password}


def set_active(login_id: str, active: bool) -> None:
    with pg.cursor() as cur:
        cur.execute(
            "UPDATE billing.distributor_logins SET is_active = %s WHERE id = %s RETURNING id",
            (active, login_id),
        )
        if not cur.fetchone():
            raise PartnerError(404, "not_found", "Login not found")
        if not active:
            cur.execute("DELETE FROM billing.distributor_sessions WHERE login_id = %s", (login_id,))


def _open_session(cur, login_id: str) -> str:
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    cur.execute(
        "UPDATE billing.distributor_logins SET failed_attempts = 0, locked_until = NULL, "
        "last_login_at = now() WHERE id = %s",
        (login_id,),
    )
    cur.execute("DELETE FROM billing.distributor_sessions WHERE expires_at <= now()")
    cur.execute(
        "INSERT INTO billing.distributor_sessions (token_hash, login_id, expires_at) "
        "VALUES (%s, %s, now() + make_interval(days => %s))",
        (_digest(token), login_id, SESSION_DAYS),
    )
    return token


def sign_in(email: str, password: str) -> str:
    """
    Check a password and open a session, returning its token. Wrong guesses are
    counted under a row lock and committed before the error is raised.
    """
    wrong = PartnerError(401, "wrong_login", "Wrong email or password.")
    error: Optional[PartnerError] = None
    token = ""
    with pg.cursor() as cur:
        cur.execute(
            "SELECT id, password_hash, password_salt, is_active, failed_attempts, locked_until "
            "FROM billing.distributor_logins WHERE email = %s FOR UPDATE",
            (email.strip().lower(),),
        )
        r = cur.fetchone()
        if not r:
            _hash(password, "00" * 16)  # take as long as a real check
            error = wrong
        elif r[5] and r[5] > datetime.now(timezone.utc):
            error = PartnerError(429, "login_locked", "Too many wrong passwords. Try again in a few minutes.")
        elif not hmac.compare_digest(_hash(password, r[2]), r[1]):
            failed = r[4] + 1
            lock = failed >= MAX_FAILED_ATTEMPTS
            cur.execute(
                "UPDATE billing.distributor_logins SET failed_attempts = %s, "
                "locked_until = CASE WHEN %s THEN now() + make_interval(mins => %s) "
                "ELSE locked_until END WHERE id = %s",
                (0 if lock else failed, lock, LOCK_MINUTES, r[0]),
            )
            error = wrong
        elif not r[3]:
            error = _suspended()
        else:
            token = _open_session(cur, r[0])
    if error:
        raise error
    return token


def session_account(token: str) -> Optional[Dict[str, str]]:
    """The distributor behind a session token, as the partner routes expect it."""
    with pg.cursor(commit=False) as cur:
        cur.execute(
            f"SELECT {_COMPANY_ID}, l.email, trim(l.company_name), l.id FROM billing.distributor_sessions s "
            "JOIN billing.distributor_logins l ON l.id = s.login_id "
            "WHERE s.token_hash = %s AND s.expires_at > now() AND l.is_active",
            (_digest(token),),
        )
        r = cur.fetchone()
    return {"id": r[0], "email": r[1], "company_name": r[2], "login_id": r[3]} if r else None


def sign_out(token: str) -> None:
    with pg.cursor() as cur:
        cur.execute("DELETE FROM billing.distributor_sessions WHERE token_hash = %s", (_digest(token),))


# ── Passkeys (checked in services/distributor_passkeys.py) ───────────────────

def passkey_ids(login_id: str) -> List[str]:
    with pg.cursor(commit=False) as cur:
        cur.execute("SELECT credential_id FROM billing.distributor_passkeys WHERE login_id = %s", (login_id,))
        return [r[0] for r in cur.fetchall()]


def passkey(credential_id: str) -> Optional[Dict[str, Any]]:
    with pg.cursor(commit=False) as cur:
        cur.execute(
            "SELECT credential_id, login_id, public_key, sign_count "
            "FROM billing.distributor_passkeys WHERE credential_id = %s",
            (credential_id,),
        )
        r = cur.fetchone()
    return dict(zip(("credential_id", "login_id", "public_key", "sign_count"), r)) if r else None


def add_passkey(login_id: str, credential_id: str, public_key: str, sign_count: int) -> None:
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO billing.distributor_passkeys (credential_id, login_id, public_key, sign_count) "
            "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
            (credential_id, login_id, public_key, sign_count),
        )


def spend_challenge(jti: str, expires_at: datetime) -> bool:
    """True the first time a challenge is used, False on any replay."""
    with pg.cursor() as cur:
        cur.execute("DELETE FROM billing.distributor_used_challenges WHERE expires_at < now()")
        cur.execute(
            "INSERT INTO billing.distributor_used_challenges (jti, expires_at) "
            "VALUES (%s, %s) ON CONFLICT DO NOTHING RETURNING jti",
            (jti, expires_at),
        )
        return cur.fetchone() is not None


def passkey_sign_in(credential_id: str, login_id: str, sign_count: int) -> str:
    with pg.cursor() as cur:
        cur.execute("SELECT is_active FROM billing.distributor_logins WHERE id = %s FOR UPDATE", (login_id,))
        r = cur.fetchone()
        if not r or not r[0]:
            raise _suspended()
        cur.execute(
            "UPDATE billing.distributor_passkeys SET sign_count = %s, last_used_at = now() "
            "WHERE credential_id = %s",
            (sign_count, credential_id),
        )
        return _open_session(cur, login_id)

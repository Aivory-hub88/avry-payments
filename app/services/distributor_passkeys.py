"""
Passkeys for distributor logins at partner.aivory.uk.

The sign-in prompt starts from avry-backend's challenge, because the browser
cannot tell us beforehand whether a distributor's or an Aivory superadmin's
passkey will answer it. Both services share JWT_SECRET, so whichever one knows
the passkey can open the challenge. Registration challenges are ours alone and
signed with a derived key, so no service can take one for an access token.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict

import jwt
from webauthn import (
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from app import auth
from app.database import distributor_repo
from app.database.partner_repo import PartnerError

MAX_PASSKEYS = 10
_CHALLENGE_MINUTES = 5


def _rp_id() -> str:
    return os.getenv("PASSKEY_RP_ID", "aivory.uk").strip()


def _origin() -> str:
    return os.getenv("PARTNER_ORIGIN", "https://partner.aivory.uk").strip()


def _registration_key() -> str:
    return f"{auth.JWT_SECRET}:distributor-passkey"


def _open(token: str, key: str, purpose: str) -> Dict[str, Any]:
    """Validate a challenge token and spend it: it opens exactly once."""
    try:
        data = jwt.decode(token, key, algorithms=[auth.JWT_ALGORITHM], options={"require": ["exp", "jti"]})
    except jwt.InvalidTokenError:
        raise PartnerError(400, "passkey_expired", "The passkey request expired. Try again.")
    if data.get("purpose") != purpose or not data.get("challenge"):
        raise PartnerError(400, "passkey_invalid", "Invalid passkey request.")
    if not distributor_repo.spend_challenge(data["jti"], datetime.fromtimestamp(data["exp"], tz=timezone.utc)):
        raise PartnerError(400, "passkey_used", "The passkey request was already used. Try again.")
    return data


def registration_options(account: Dict[str, str]) -> Dict[str, Any]:
    existing = distributor_repo.passkey_ids(account["login_id"])
    if len(existing) >= MAX_PASSKEYS:
        raise PartnerError(400, "passkey_limit", "This login already has the maximum number of passkeys.")
    options = generate_registration_options(
        rp_id=_rp_id(),
        rp_name="Aivory Partner",
        user_id=account["login_id"].encode(),
        # Told apart from an Aivory account passkey for the same email.
        user_name=f"{account['email']} (Partner)",
        user_display_name=f"{account['company_name']} (Partner)",
        exclude_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(i)) for i in existing],
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.PREFERRED,
        ),
    )
    token = jwt.encode(
        {
            "purpose": "register",
            "jti": uuid.uuid4().hex,
            "login_id": account["login_id"],
            "challenge": bytes_to_base64url(options.challenge),
            "exp": datetime.now(timezone.utc) + timedelta(minutes=_CHALLENGE_MINUTES),
        },
        _registration_key(),
        algorithm=auth.JWT_ALGORITHM,
    )
    return {"options": json.loads(options_to_json(options)), "challenge_token": token}


def register(account: Dict[str, str], challenge_token: str, credential: Dict[str, Any]) -> None:
    data = _open(challenge_token, _registration_key(), "register")
    if data.get("login_id") != account["login_id"]:
        raise PartnerError(400, "passkey_invalid", "Invalid passkey request.")
    try:
        verified = verify_registration_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(data["challenge"]),
            expected_rp_id=_rp_id(),
            expected_origin=_origin(),
            require_user_verification=False,
        )
    except Exception:
        raise PartnerError(400, "passkey_invalid", "The passkey could not be verified.")
    distributor_repo.add_passkey(
        account["login_id"],
        bytes_to_base64url(verified.credential_id),
        bytes_to_base64url(verified.credential_public_key),
        verified.sign_count,
    )


def sign_in(challenge_token: str, credential: Dict[str, Any]) -> str:
    """Open a session for the login owning this passkey. 404: not one of ours."""
    stored = distributor_repo.passkey(str(credential.get("id") or ""))
    if not stored:
        raise PartnerError(404, "unknown_passkey", "Passkey not recognised.")
    data = _open(challenge_token, auth.JWT_SECRET, "login")
    if data.get("type") != "passkey_challenge":
        raise PartnerError(400, "passkey_invalid", "Invalid passkey request.")
    try:
        verified = verify_authentication_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(data["challenge"]),
            expected_rp_id=_rp_id(),
            expected_origin=_origin(),
            credential_public_key=base64url_to_bytes(stored["public_key"]),
            credential_current_sign_count=stored["sign_count"],
            require_user_verification=False,
        )
    except Exception:
        raise PartnerError(401, "passkey_invalid", "The passkey could not be verified.")
    return distributor_repo.passkey_sign_in(stored["credential_id"], stored["login_id"], verified.new_sign_count)

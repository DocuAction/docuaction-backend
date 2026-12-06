"""Validation profiles for application-issued tokens.

Every token the application signs is issued for one purpose, and every place
that verifies one accepts exactly one purpose (RFC 8725 s3.12: tokens of
different kinds are told apart by a required claim value, so one kind is never
valid where another is expected).

* ``mint`` is the only way application code signs a token. It stamps the
  purpose last, so a value supplied by a caller cannot survive.
* ``decode_for_purpose`` is the only way application code verifies one. The
  purpose is a required argument and there is no "any purpose" form. A token
  whose purpose claim is absent, not a string, or anything other than the exact
  expected value is rejected.

Signature, algorithm, key, ``exp`` and ``aud`` handling are unchanged; they are
done by ``app.core.jwt_codec.decode_hs256`` before anything here runs.

The purpose is carried in the payload claim the application has always used:
``type`` for user-bound tokens and ``typ`` for the sign-in state token. The
names are kept so tokens already issued remain valid and an earlier revision
accepts what this one issues. A token carrying BOTH claims is rejected by every
profile.

tests/test_token_purpose_profiles.py pins the full matrix.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.core.jwt_codec import JWTClaimsError, JWTError, decode_hs256, encode_hs256

ACCESS = "access"
REFRESH = "refresh"
PASSWORD_RESET = "password_reset"          # reset links and invitation set-password links
EMAIL_VERIFICATION = "email_verification"
OAUTH_STATE = "oauth_state"
SELF_TEST = "self_test"                    # platform self-check round trip; no endpoint accepts it
LEGACY_ACCESS = "legacy_access"            # app/services/auth.py only (its routers are not mounted)

_TYPE = "type"
_TYP = "typ"
_PURPOSE_CLAIMS = (_TYPE, _TYP)

# purpose -> (claim that carries it, whether the token must name a subject)
_PROFILES: dict[str, tuple[str, bool]] = {
    ACCESS: (_TYPE, True),
    REFRESH: (_TYPE, True),
    PASSWORD_RESET: (_TYPE, True),
    EMAIL_VERIFICATION: (_TYPE, True),
    OAUTH_STATE: (_TYP, False),
    SELF_TEST: (_TYPE, True),
    LEGACY_ACCESS: (_TYPE, True),
}
PURPOSES = tuple(_PROFILES)

# What a rejection may say about the presented token. Never the claim value.
MISSING = "missing"
UNRECOGNISED = "unrecognised"
AMBIGUOUS = "ambiguous"
PRESENTED_CATEGORIES = frozenset(PURPOSES) | {MISSING, UNRECOGNISED, AMBIGUOUS}


class TokenPurposeError(JWTClaimsError):
    """A correctly signed, unexpired token was presented where another purpose
    is required. ``expected`` and ``presented`` are fixed category names that
    are safe to log; neither is taken verbatim from the token."""

    def __init__(self, expected: str, presented: str):
        super().__init__("token purpose does not match the validation profile")
        self.expected = expected
        self.presented = presented


def _profile(purpose: Any) -> tuple[str, bool]:
    if not isinstance(purpose, str) or purpose not in _PROFILES:
        raise JWTError("unknown validation profile")
    return _PROFILES[purpose]


def _category(claims: Mapping[str, Any]) -> str:
    """Describe the purpose a token presents using fixed names only."""
    present = [name for name in _PURPOSE_CLAIMS if name in claims]
    if not present:
        return MISSING
    if len(present) > 1:
        return AMBIGUOUS
    value = claims[present[0]]
    if isinstance(value, str) and value in _PROFILES and _PROFILES[value][0] == present[0]:
        return value
    return UNRECOGNISED


def check_purpose(claims: Mapping[str, Any], purpose: str) -> None:
    """Raise unless verified ``claims`` satisfy the profile for ``purpose``."""
    claim, subject_bound = _profile(purpose)
    value = claims.get(claim)
    exclusive = all(name not in claims for name in _PURPOSE_CLAIMS if name != claim)
    if not (isinstance(value, str) and value == purpose and exclusive):
        raise TokenPurposeError(purpose, _category(claims))
    if subject_bound:
        sub = claims.get("sub")
        if not isinstance(sub, str) or not sub:
            raise JWTClaimsError("missing required claim: sub")


def decode_for_purpose(token: Any, secret: Any, purpose: str) -> dict:
    """Verify an application token and require it to be of ``purpose``.

    Raises ``TokenPurposeError`` when the token is genuine but of another (or
    no) purpose, and another ``JWTError`` for every other failure.
    """
    _profile(purpose)
    claims = decode_hs256(token, secret)
    check_purpose(claims, purpose)
    return claims


def mint(claims: Mapping[str, Any], secret: Any, purpose: str) -> str:
    """Sign ``claims`` as a token of ``purpose``. The purpose is stamped after
    the caller's data is copied; the other purpose claim is not permitted."""
    claim, _ = _profile(purpose)
    payload = dict(claims)
    if any(name in payload for name in _PURPOSE_CLAIMS if name != claim):
        raise JWTError("claims carry a purpose claim of another profile")
    payload[claim] = purpose
    return encode_hs256(payload, secret)

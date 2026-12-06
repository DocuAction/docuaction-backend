"""The one place in ``app/`` that touches a JWT library.

Replaces python-jose (2026-12-05). python-jose 3.5.0 is its last release and
carries GHSA-3qf3-8w2g-rqmx (algorithm-confusion guard bypassed by DER public
keys) and GHSA-7jv8-hwmh-86qc (zero-length HMAC secret accepted), neither with a
patched version. The implementation underneath is PyJWT, pinned in
requirements.txt.

Why a wrapper instead of ``import jwt`` at each call site:

* **The algorithm is not a parameter.** Each function verifies exactly one
  algorithm, written here as a literal. No caller can pass a list, widen it, or
  take it from a token header, so HS256/RS256 confusion and ``alg=none`` are
  closed by construction rather than by every call site remembering to.
* **The key is checked on every call**, not only at startup. app/core/config.py
  already refuses to start on a SECRET_KEY under 64 characters; this is the
  second line for anything that reaches a signing call some other way (a
  settings object patched after import, the legacy app/config.py default). An
  empty or short HMAC key never signs and never verifies.
* **Only ``JWTError`` (or a subclass) leaves a decode function.** Call sites map
  ``JWTError`` to their existing 401/400; anything else would become a 500.
* **The exception names are the ones the code already used.** The Entra
  validator logs ``"invalid_" + type(e).__name__.lower()`` as a stable reason
  code, so ``JWTError`` / ``JWTClaimsError`` / ``ExpiredSignatureError`` are kept
  as this module's own classes and PyJWT's exceptions are translated onto them
  with the same partition python-jose had.

tests/test_jwt_codec.py pins all of the above, including that no other module
under app/ imports ``jwt`` or ``jose``.
"""
from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import jwt as _pyjwt
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from jwt import exceptions as _exc
from jwt.algorithms import RSAAlgorithm

logger = logging.getLogger("docuaction.jwt")

HS256 = "HS256"
RS256 = "RS256"

# RFC 7518 s3.2: an HS256 key MUST be at least 256 bits.
MIN_HMAC_KEY_BYTES = 32
# RFC 7518 s3.3: an RS256 key MUST be at least 2048 bits.
MIN_RSA_KEY_BITS = 2048

# Private JWK members (RFC 7518 s6.3.2). A verification key that carries any of
# them is a private key and is refused outright.
_RSA_PRIVATE_MEMBERS = ("d", "p", "q", "dp", "dq", "qi", "oth")


class JWTError(Exception):
    """A token could not be produced or was not accepted. Base class."""


class ExpiredSignatureError(JWTError):
    """The token's ``exp`` has passed."""


class JWTClaimsError(JWTError):
    """A registered claim is present but wrong (aud, iss, nbf, iat, sub, jti)."""


# Private instances, so the key-length enforcement cannot be switched off by a
# per-call option and cannot be affected by anything else in the process that
# uses the module-level ``jwt`` API (msal does).
_JWT = _pyjwt.PyJWT(options={"enforce_minimum_key_length": True})

_CLAIM_ERRORS = (
    _exc.InvalidAudienceError,
    _exc.InvalidIssuerError,
    _exc.ImmatureSignatureError,
    _exc.InvalidIssuedAtError,
    _exc.InvalidSubjectError,
    _exc.InvalidJTIError,
)


def _translate(exc: BaseException) -> JWTError:
    """Map whatever the implementation raised onto this module's three classes.

    The partition is python-jose's, measured against 3.5.0 before it was removed
    (qa-evidence/2026-12-05-overnight-execution/agent11-backend-security):
    expired -> ExpiredSignatureError; wrong aud/iss, nbf/iat, non-string sub,
    non-integer exp -> JWTClaimsError; bad signature, MISSING required claim,
    malformed, wrong algorithm, bad key -> plain JWTError.
    """
    if isinstance(exc, JWTError):
        return exc
    if isinstance(exc, _exc.ExpiredSignatureError):
        return ExpiredSignatureError("Signature has expired")
    if isinstance(exc, _exc.MissingRequiredClaimError):
        return JWTError(f"missing required claim: {exc.claim}")
    if isinstance(exc, _CLAIM_ERRORS):
        return JWTClaimsError(type(exc).__name__)
    if isinstance(exc, _exc.DecodeError) and "claim (" in str(exc):
        # PyJWT reports a non-integer exp/nbf as DecodeError; it is a claim fault.
        return JWTClaimsError("time claim must be an integer")
    if isinstance(exc, _exc.PyJWTError):
        return JWTError(type(exc).__name__)
    # Not a JWT-library error at all (a TypeError on a crafted claim, say). Fail
    # closed as an invalid token; record the type so it is not silent. Never the
    # token, never the key.
    logger.warning("unexpected %s while handling a token; treated as invalid",
                   type(exc).__name__)
    return JWTError("token could not be processed")


def _hmac_key(secret: Any) -> bytes:
    """The HMAC key as bytes, or JWTError. Empty and short keys are refused."""
    if isinstance(secret, str):
        key = secret.encode("utf-8")
    elif isinstance(secret, (bytes, bytearray)):
        key = bytes(secret)
    else:
        raise JWTError("signing key is not configured")
    if len(key) < MIN_HMAC_KEY_BYTES:
        # Deliberately says nothing about the value beyond "too short".
        raise JWTError(
            f"signing key is empty or shorter than {MIN_HMAC_KEY_BYTES} bytes")
    return key


def encode_hs256(claims: Mapping[str, Any], secret: Any) -> str:
    """Sign ``claims`` with HS256. ``datetime`` values in exp/iat/nbf are
    converted to integer seconds (UTC), as before."""
    key = _hmac_key(secret)
    try:
        return _JWT.encode(dict(claims), key, algorithm=HS256)
    except _exc.PyJWTError as exc:
        raise _translate(exc) from None
    except TypeError:
        # A claim value the JSON encoder cannot serialise (a raw UUID, a set, ...).
        # Callers handle this module's JWTError, so say so in that type. The
        # message names no claim and no value.
        raise JWTError("claims are not JSON serialisable") from None


def decode_hs256(token: Any, secret: Any) -> dict:
    """Verify an application-issued HS256 token and return its claims.

    Checked: signature (HS256 only), ``exp`` present and not passed, ``nbf`` if
    present, ``sub``/``jti`` are strings if present, ``iat`` numeric if present,
    and no ``aud`` (no application token carries one; a token that does is not
    ours). No leeway.
    """
    key = _hmac_key(secret)
    try:
        claims = _JWT.decode(
            token, key, algorithms=[HS256],
            # verify_iat is off because in PyJWT it ALSO rejects an iat in the
            # future, which python-jose never did; with zero leeway that turns
            # sub-second clock skew between two hosts into a 401 right after
            # login. The numeric half of the check is done below instead.
            options={"require": ["exp"], "verify_iat": False},
        )
    except Exception as exc:  # noqa: BLE001 - see _translate
        raise _translate(exc) from None
    if "aud" in claims:
        raise JWTClaimsError("Invalid audience")
    if "iat" in claims:
        try:
            int(claims["iat"])
        except (TypeError, ValueError, OverflowError):
            raise JWTClaimsError("Issued At claim (iat) must be an integer") from None
    return claims


def unverified_alg_and_kid(token: Any) -> tuple:
    """``(alg, kid)`` from the token's header, WITHOUT verifying anything.

    The only unverified read this module offers, and deliberately this narrow: two
    values, each a ``str`` or ``None``. It exists so the Entra validator can refuse
    a non-RS256 token early and pick which tenant key to verify with. It returns no
    claim and no other header member (``jku``, ``jwk``, ``x5u``, ``x5c`` are never
    exposed), so nothing read here can identify a user or be used to choose a key
    source. The algorithm actually used to verify is fixed inside
    ``decode_rs256_jwk``; this ``alg`` cannot widen it. There is no function in this
    module that returns the payload of an unverified token.
    """
    try:
        header = _pyjwt.get_unverified_header(token)
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc) from None
    alg, kid = header.get("alg"), header.get("kid")
    return (alg if isinstance(alg, str) else None, kid if isinstance(kid, str) else None)


def _rsa_public_key(jwk: Any) -> RSAPublicKey:
    """An RSA public key built from a JWKS entry, or JWTError."""
    if not isinstance(jwk, Mapping) or jwk.get("kty") != "RSA":
        raise JWTError("verification key is not an RSA JWK")
    if any(member in jwk for member in _RSA_PRIVATE_MEMBERS):
        raise JWTError("verification key carries private key material")
    if jwk.get("use") not in (None, "sig"):
        raise JWTError("verification key is not a signature key")
    if jwk.get("alg") not in (None, RS256):
        raise JWTError("verification key is bound to another algorithm")
    try:
        # Only the two public members are passed on, whatever else the entry has.
        key = RSAAlgorithm.from_jwk({"kty": "RSA", "n": jwk["n"], "e": jwk["e"]})
    except Exception:  # noqa: BLE001
        raise JWTError("verification key could not be loaded") from None
    if not isinstance(key, RSAPublicKey) or key.key_size < MIN_RSA_KEY_BITS:
        raise JWTError("verification key is not an RSA public key of adequate size")
    return key


def decode_rs256_jwk(token: Any, jwk: Any, *, audience: str, issuer: str,
                     leeway: float = 0,
                     require: tuple = ("exp", "iss", "aud", "sub")) -> dict:
    """Verify an externally issued RS256 token against one JWKS entry.

    The key is turned into an RSA public-key object before it reaches the
    verifier and the allow-list is RS256 alone, so the same bytes can never be
    used as an HMAC secret. ``audience`` and ``issuer`` are mandatory and must be
    non-empty.
    """
    if not isinstance(audience, str) or not audience or not isinstance(issuer, str) or not issuer:
        raise JWTError("audience and issuer must be configured")
    key = _rsa_public_key(jwk)
    try:
        return _JWT.decode(
            token, key, algorithms=[RS256], audience=audience, issuer=issuer,
            leeway=leeway, options={"require": list(require)},
        )
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc) from None

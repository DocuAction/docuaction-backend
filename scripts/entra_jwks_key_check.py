"""Offline check of a saved Entra JWKS document against the codec's key rules.

WHY. Entra ID-token validation is always enforced. Every SSO sign-in therefore
depends on the tenant's published signing keys being accepted by
`app.core.jwt_codec._rsa_public_key` (kty RSA, modulus >= 2048 bits, `use`
absent or `sig`, `alg` absent or RS256, no private members). If a published key
is refused, tokens signed with it are rejected and those users cannot sign in.
This script answers, before a deployment, whether that would happen with the
keys published on the day the document was saved.

It makes NO network call and reads no secret: a JWKS document is public. Save
it yourself (a browser or curl against
https://login.microsoftonline.com/<tenant-id>/discovery/v2.0/keys) and pass the
file. Only key ids, key sizes and PASS/FAIL are printed.

    python scripts/entra_jwks_key_check.py path/to/keys.json

Exit 0: every key passes. Exit 1: at least one key fails (do not deploy until
understood). Exit 2: the file is not a JWKS document. A pass covers only the
keys in that file; Microsoft rotates signing keys without notice.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, List, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def check_keys(document: Any) -> List[Tuple[str, bool, str]]:
    """[(kid, passed, detail)] for every entry, using the real codec rule."""
    from app.core.jwt_codec import JWTError, _rsa_public_key

    keys = document.get("keys") if isinstance(document, dict) else None
    if not isinstance(keys, list) or not keys:
        raise ValueError("not a JWKS document: expected an object with a non-empty 'keys' list")
    out = []
    for n, jwk in enumerate(keys):
        kid = str((jwk.get("kid") if isinstance(jwk, dict) else None) or f"<entry {n}>")[:64]
        try:
            key = _rsa_public_key(jwk)
        except JWTError as exc:
            out.append((kid, False, str(exc)[:120]))
        else:
            out.append((kid, True, f"RSA {key.key_size} bits"))
    return out


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("jwks_file", type=Path, help="a saved JWKS document (public keys only)")
    args = ap.parse_args(argv)
    try:
        results = check_keys(json.loads(args.jwks_file.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        print(f"NOT CHECKED: {exc}", file=sys.stderr)
        return 2
    for kid, passed, detail in results:
        print(f"{'PASS' if passed else 'FAIL'}  kid={kid}  {detail}")
    failed = sum(1 for _, passed, _ in results if not passed)
    print(f"{len(results)} key(s) checked, {failed} failed. "
          + ("Every published key would be accepted." if not failed else
             "Tokens signed with a FAILED key would be rejected: SSO sign-in would fail for them."))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

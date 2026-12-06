"""scripts/entra_jwks_key_check.py: offline PASS/FAIL of a saved JWKS document.

No network. Keys are built from public numbers only; nothing is generated.
"""

from __future__ import annotations

import base64
import json

from scripts import entra_jwks_key_check as chk


def _b64u(n: int) -> str:
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _jwk(bits: int, kid: str, **extra):
    # A modulus of the right SIZE is all the codec's rule inspects; these are
    # public numbers with no matching private key anywhere.
    n = (1 << (bits - 1)) | (1 << (bits // 2)) | 1
    return {"kty": "RSA", "kid": kid, "use": "sig", "n": _b64u(n), "e": "AQAB", **extra}


def test_adequate_keys_pass_and_exit_zero(tmp_path, capsys):
    f = tmp_path / "keys.json"
    f.write_text(json.dumps({"keys": [_jwk(2048, "a"), _jwk(4096, "b")]}), encoding="utf-8")
    assert chk.main([str(f)]) == 0
    out = capsys.readouterr().out
    assert "PASS  kid=a  RSA 2048 bits" in out and "PASS  kid=b  RSA 4096 bits" in out
    assert "2 key(s) checked, 0 failed" in out


def test_a_key_the_codec_would_refuse_fails_and_exits_one(tmp_path, capsys):
    f = tmp_path / "keys.json"
    f.write_text(json.dumps({"keys": [
        _jwk(2048, "good"), _jwk(1024, "short"), _jwk(2048, "enc", use="enc"),
        _jwk(2048, "ps", alg="PS256"), {"kty": "EC", "kid": "ec"}, _jwk(2048, "priv", d="AQAB")]}),
        encoding="utf-8")
    assert chk.main([str(f)]) == 1
    out = capsys.readouterr().out
    assert out.count("FAIL") >= 5 and "PASS  kid=good" in out
    assert "5 failed" in out and "would be rejected" in out


def test_not_a_jwks_document_is_not_checked(tmp_path, capsys):
    f = tmp_path / "x.json"
    for body in ("{}", '{"keys": []}', "[]", "not json"):
        f.write_text(body, encoding="utf-8")
        assert chk.main([str(f)]) == 2
    assert chk.main([str(tmp_path / "absent.json")]) == 2
    assert "NOT CHECKED" in capsys.readouterr().err


def test_the_script_makes_no_network_call():
    import inspect

    src = inspect.getsource(chk)
    for needle in ("httpx", "requests", "urllib.request", "urlopen", "socket"):
        assert needle not in src

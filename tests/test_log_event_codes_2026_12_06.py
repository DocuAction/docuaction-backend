"""Two warning lines carry fixed words only (2026-12-06).

  AUTH-PURPOSE-MISMATCH        app/core/security.py
  USPS-QUOTA-UNAVAILABLE       app/tefca_registry/usps_quota.py
  USPS-QUOTA-BLOCK-NOT-STORED  app/tefca_registry/usps_quota.py

Each argument is looked up in a closed table inside the module, so a value the
caller supplies (a claim, a product string, exception text or an unexpected
class name) cannot appear in the line. No database, no network.
"""

from __future__ import annotations

import asyncio
import logging
import re

import pytest

from app.core import security
from app.core import token_purpose as tp
from app.tefca_registry import usps_quota as uq

SECRET = "hunter2-eyJhbGciOiJIUzI1NiJ9-postgresql://u:pw@db.internal/x"


def _iam(caplog):
    return [r.getMessage() for r in caplog.records if r.name == "docuaction.iam"]


def test_purpose_rejection_line_is_an_event_code_and_fixed_words(caplog):
    caplog.set_level(logging.DEBUG)
    security._log_purpose_rejection(tp.TokenPurposeError("access", "refresh"))
    (line,) = _iam(caplog)
    assert re.fullmatch(r"AUTH-PURPOSE-MISMATCH expected=access presented=refresh correlation_id=[A-Za-z0-9._:-]{0,64}", line)


@pytest.mark.parametrize("expected,presented", [
    (SECRET, "refresh"), ("access", SECRET), (None, None), (object(), ["refresh"]), ("ACCESS", "Refresh "),
])
def test_purpose_rejection_line_cannot_carry_a_value_that_is_not_a_fixed_name(caplog, expected, presented):
    caplog.set_level(logging.DEBUG)
    security._log_purpose_rejection(tp.TokenPurposeError(expected, presented))
    (line,) = _iam(caplog)
    match = re.fullmatch(r"AUTH-PURPOSE-MISMATCH expected=([a-z_]+) presented=([a-z_]+) correlation_id=[A-Za-z0-9._:-]{0,64}", line)
    assert match, line
    assert match[1] in set(tp.PURPOSES) | {"unlisted"} and match[2] in tp.PRESENTED_CATEGORIES | {"unlisted"}
    assert "hunter2" not in line and "eyJ" not in line and "db.internal" not in line


def test_purpose_rejection_correlation_id_is_cut_to_a_safe_alphabet(caplog, monkeypatch):
    from app.core import request_context

    monkeypatch.setattr(request_context, "correlation_id", lambda: "abc\r\nFORGED line " + SECRET + "x" * 200)
    caplog.set_level(logging.DEBUG)
    security._log_purpose_rejection(tp.TokenPurposeError("access", "missing"))
    (line,) = _iam(caplog)
    cid = line.rsplit("correlation_id=", 1)[1]
    assert len(cid) <= 64 and re.fullmatch(r"[A-Za-z0-9._:-]*", cid)
    assert "\n" not in line and " line " not in line and "@" not in line and "/" not in cid


def test_every_fixed_name_survives_the_check():
    for name in tp.PURPOSES:
        assert security._fixed_word(name, tp.PURPOSES) == name
    for name in tp.PRESENTED_CATEGORIES:
        assert security._fixed_word(name, sorted(tp.PRESENTED_CATEGORIES)) == name


class _Store:
    def __init__(self, exc):
        self.exc = exc

    async def acquire(self, product, limit, window_s):
        raise self.exc

    async def block(self, product, seconds):
        raise self.exc


class postgresql_u_pw_at_db_internal(Exception):       # noqa: N801 - a class NAME that looks like a secret
    pass


def _quota_lines(caplog):
    return [r.getMessage() for r in caplog.records if r.name == "docuaction.tefca.usps_quota"]


@pytest.mark.parametrize("product,word", [(uq.PRODUCT_ADDRESSES, "addresses"), (uq.PRODUCT_OAUTH, "oauth"),
                                          (SECRET, "unlisted"), ("", "unlisted")])
@pytest.mark.parametrize("exc,reason,error_class", [
    (RuntimeError(SECRET), "other", "RuntimeError"),
    (asyncio.TimeoutError(), "timeout", "TimeoutError"),
    (postgresql_u_pw_at_db_internal(SECRET), "other", "unlisted"),
])
def test_quota_lines_carry_fixed_words_only(caplog, product, word, exc, reason, error_class):
    limiter = uq.PostgresQuotaLimiter(product, 5, store=_Store(exc), timeout_s=1.0)
    caplog.set_level(logging.DEBUG)
    decision = asyncio.run(limiter.acquire())
    asyncio.run(limiter.block(30))
    assert decision.granted is False and decision.state == uq.STATE_UNAVAILABLE      # still fails closed
    assert _quota_lines(caplog) == [
        f"USPS-QUOTA-UNAVAILABLE no USPS call will be made product={word} reason={reason} error_class={error_class}",
        f"USPS-QUOTA-BLOCK-NOT-STORED product={word} error_class={error_class}",
    ]
    assert "hunter2" not in caplog.text and "db.internal" not in caplog.text and "postgresql" not in caplog.text


def test_the_health_snapshot_still_reports_the_class_name():
    """The log line changed; what /health reports did not."""
    limiter = uq.PostgresQuotaLimiter(uq.PRODUCT_ADDRESSES, 5, store=_Store(RuntimeError(SECRET)), timeout_s=1.0)
    asyncio.run(limiter.acquire())
    assert limiter.snapshot()["last_error"] == "RuntimeError"


@pytest.mark.parametrize("name", ["PermissionError", "InsufficientPrivilegeError", "InvalidPasswordError",
                                  "InvalidAuthorizationSpecificationError", "ClientAuthenticationError",
                                  "gaierror", "SSLError", "SSLCertVerificationError"])
def test_permission_authentication_dns_and_tls_classes_are_named_in_the_line(name):
    exc = type(name, (Exception,), {})(SECRET)
    assert uq._log_error_class(exc) == name
    assert all(isinstance(n, str) and n.isidentifier() for n in uq._LOG_ERROR_CLASSES)


def test_both_products_have_a_fixed_word():
    assert set(uq._LOG_PRODUCT) == {uq.PRODUCT_ADDRESSES, uq.PRODUCT_OAUTH}

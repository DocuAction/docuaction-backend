"""USPS v3 client: behaviours the earlier suites did not pin down (2026-12-05).

Gate 4A review of PR #215 checked the client against the USPS documentation
(token: POST /oauth2/v3/token with a JSON body; address: GET
/addresses/v3/address with a Bearer token; the token response's `expires_in`
is shown as a STRING in USPS's own example) and against the controlled-response
suites `test_usps_client.py` and `test_usps_auth_failure_2026_11_13.py`. The gaps
found are covered here:

  - a token is refreshed because its lifetime ran out (not only after a 401),
    including when `expires_in` arrives as a string;
  - a request that times out on every attempt is retried a bounded number of
    times on the documented backoff schedule, then reported unavailable;
  - 500 / 502 / 504 are bounded the same way, and five such failures open the
    breaker so no further network call is made;
  - a 429 that clears on retry is a normal USPS answer;
  - a token endpoint that is busy (429 / 503) is a source outage, not a
    rejected credential, and is not held;
  - the default (viewer-readable) health payload never carries USPS's
    rejection detail.

Every response is CONTROLLED (httpx.MockTransport). No test calls USPS.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest

from app.tefca_registry import usps_client as uc
from app.tefca_registry.usps_client import USPSClient

SECRET = "client-secret-do-not-log-xyz789"
CLIENT_ID = "consumer-key-do-not-echo-123"
ADDRESS_OK = {"address": {"streetAddress": "123 N MAIN ST", "city": "SPRINGFIELD", "state": "VA",
                          "ZIPCode": "22150", "ZIPPlus4": "1234"},
              "additionalInfo": {"DPVConfirmation": "Y"}}


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


def _client(handler, **kw) -> USPSClient:
    kw.setdefault("environment", "production")
    client = USPSClient(client_id=CLIENT_ID, client_secret=SECRET,
                        transport=httpx.MockTransport(handler), **kw)
    client.slept = []

    async def _sleep(seconds):
        client.slept.append(seconds)

    client._sleep = _sleep
    client._jitter = lambda ceiling: ceiling   # deterministic: assert the ceilings
    return client


def _check(client):
    return asyncio.run(client.standardize("123 Main St", city="Springfield", state="VA"))


# -- token lifecycle -----------------------------------------------------------

def test_a_token_is_reused_inside_its_lifetime_and_refreshed_when_it_runs_out():
    """USPS's example token response gives expires_in as a string."""
    clock = FakeClock()
    calls = {"token": 0, "address": 0, "bearer": []}

    def handler(request):
        if request.url.path == uc.OAUTH_ENDPOINT:
            calls["token"] += 1
            return httpx.Response(200, json={"access_token": f"tok{calls['token']}",
                                             "token_type": "Bearer", "expires_in": "3599"})
        calls["address"] += 1
        calls["bearer"].append(request.headers["Authorization"])
        return httpx.Response(200, json=ADDRESS_OK)

    client = _client(handler, clock=clock)
    assert _check(client).available is True
    clock.advance(3599 - uc.TOKEN_REFRESH_MARGIN_S - 1)     # still inside the margin
    assert _check(client).available is True
    assert calls["token"] == 1
    clock.advance(2)                                         # past expiry minus margin
    assert _check(client).available is True
    assert calls["token"] == 2, "an expired token was not refreshed"
    assert calls["bearer"] == ["Bearer tok1", "Bearer tok1", "Bearer tok2"]


def test_the_token_request_is_the_documented_json_client_credentials_body():
    seen = {}

    def handler(request):
        if request.url.path == uc.OAUTH_ENDPOINT:
            seen["method"] = request.method
            seen["content_type"] = request.headers.get("content-type")
            seen["body"] = request.read()
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        seen["address_method"] = request.method
        seen["address_path"] = request.url.path
        return httpx.Response(200, json=ADDRESS_OK)

    client = _client(handler)
    _check(client)
    import json
    assert seen["method"] == "POST" and seen["content_type"].startswith("application/json")
    assert json.loads(seen["body"]) == {"grant_type": "client_credentials",
                                        "client_id": CLIENT_ID, "client_secret": SECRET}
    assert (seen["address_method"], seen["address_path"]) == ("GET", "/addresses/v3/address")
    assert str(client._http.base_url).rstrip("/") == "https://apis.usps.com"


# -- timeouts and bounded retry -------------------------------------------------

def test_the_http_client_carries_the_configured_timeout():
    client = _client(lambda r: httpx.Response(200, json=ADDRESS_OK), timeout_s=7.5)
    t = client._http.timeout
    assert (t.connect, t.read, t.write, t.pool) == (7.5, 7.5, 7.5, 7.5)


def test_a_request_that_always_times_out_is_retried_on_the_schedule_then_reported_unavailable():
    calls = {"address": 0}

    def handler(request):
        if request.url.path == uc.OAUTH_ENDPOINT:
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        calls["address"] += 1
        raise httpx.ReadTimeout("synthetic read timeout")

    client = _client(handler)
    result = _check(client)
    assert result.available is False and result.method == "usps_error"
    assert result.failure_kind == uc.FAILURE_UPSTREAM
    assert calls["address"] == 1 + uc.MAX_RETRIES
    assert client.slept == list(uc.BACKOFF_SCHEDULE)


@pytest.mark.parametrize("status", [500, 502, 504])
def test_server_errors_are_bounded_then_open_the_breaker_without_further_calls(status):
    calls = {"address": 0}

    def handler(request):
        if request.url.path == uc.OAUTH_ENDPOINT:
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        calls["address"] += 1
        return httpx.Response(status)

    client = _client(handler)
    first = _check(client)
    assert first.failure_kind == uc.FAILURE_UPSTREAM and f"HTTP {status}" in first.error
    assert calls["address"] == 1 + uc.MAX_RETRIES
    for _ in range(uc.CIRCUIT_FAILURE_THRESHOLD - 1):
        _check(client)
    made = calls["address"]
    blocked = _check(client)
    assert blocked.failure_kind == uc.FAILURE_CIRCUIT_OPEN
    assert calls["address"] == made, "an open breaker still called USPS"
    assert client.health()["status"] == "Circuit breaker open"


def test_a_429_that_clears_on_retry_is_an_ordinary_usps_answer():
    calls = {"address": 0}

    def handler(request):
        if request.url.path == uc.OAUTH_ENDPOINT:
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        calls["address"] += 1
        if calls["address"] == 1:
            return httpx.Response(429, json={"error": {"code": "429"}})
        return httpx.Response(200, json=ADDRESS_OK)

    client = _client(handler)
    result = _check(client)
    assert result.available is True and result.method == "usps_api"
    assert client.slept == [uc.BACKOFF_SCHEDULE[0]]
    assert client.circuit.consecutive_failures == 0


# -- source unavailable at the token endpoint -----------------------------------

# 2026-12-05 (resilience branch): a 429 from the token endpoint is now named
# `rate_limited` rather than `upstream_error`; it is still not held as a
# rejected credential, which is what this test is about.
@pytest.mark.parametrize("status,kind", [(429, uc.FAILURE_RATE_LIMITED),
                                         (503, uc.FAILURE_UPSTREAM)])
def test_a_busy_token_endpoint_is_a_source_outage_not_a_rejected_credential(status, kind):
    calls = {"token": 0, "address": 0}

    def handler(request):
        if request.url.path == uc.OAUTH_ENDPOINT:
            calls["token"] += 1
            return httpx.Response(status, json={"error": "temporarily_unavailable"})
        calls["address"] += 1
        return httpx.Response(200, json=ADDRESS_OK)

    client = _client(handler, clock=FakeClock())
    first = _check(client)
    assert first.available is False and first.method == "usps_error"
    assert first.failure_kind == kind
    assert first.dpv_confirmed is False and first.standardized_street is None
    assert calls["address"] == 0
    _check(client)
    assert calls["token"] == 2, "an outage was held as if the credential were rejected"
    assert client.health()["status"] != "Authentication failed"


# -- diagnostics stay admin-only ------------------------------------------------

def test_the_default_health_payload_never_carries_the_rejection_detail():
    def handler(request):
        return httpx.Response(401, json={"error": "invalid_client",
                                         "error_description": "InvalidApiKey: not approved"})

    client = _client(handler, clock=FakeClock())
    _check(client)
    default = client.health()
    assert default["status"] == "Authentication failed"
    assert not {"auth_error", "auth_retry_in_s", "action_required"} & set(default)
    admin = client.health(include_auth_detail=True)
    assert admin["auth_error"]["usps_error"] == "invalid_client"
    assert SECRET not in repr(admin) and CLIENT_ID not in repr(admin)

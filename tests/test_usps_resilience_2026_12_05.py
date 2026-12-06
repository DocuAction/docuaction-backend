"""USPS v3 client resilience (2026-12-05): Retry-After, jittered backoff,
hourly call budget, and a token response that cannot be used (finding F-10).

Every response is CONTROLLED (httpx.MockTransport). No test calls USPS and no
test sleeps: waits are recorded, not taken.
"""
from __future__ import annotations

import asyncio
import email.utils

import httpx
import pytest

from app.tefca_registry import usps_client as uc
from app.tefca_registry.usps_client import QuotaLimiter, USPSClient, _retry_after_seconds

SECRET = "client-secret-do-not-log-xyz789"
CLIENT_ID = "consumer-key-do-not-echo-123"
ADDRESS_OK = {"address": {"streetAddress": "123 N MAIN ST", "city": "SPRINGFIELD", "state": "VA",
                          "ZIPCode": "22150", "ZIPPlus4": "1234"},
              "additionalInfo": {"DPVConfirmation": "Y"}}
WALL = 1_800_000_000.0           # a fixed wall-clock instant for HTTP-date tests


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


def _client(handler, **kw) -> USPSClient:
    kw.setdefault("environment", "production")
    kw.setdefault("wallclock", lambda: WALL)
    client = USPSClient(client_id=CLIENT_ID, client_secret=SECRET,
                        transport=httpx.MockTransport(handler), **kw)
    client.slept = []

    async def _sleep(seconds):
        client.slept.append(seconds)

    client._sleep = _sleep
    return client


def _check(client):
    return asyncio.run(client.standardize("123 Main St", city="Springfield", state="VA"))


def _token_ok():
    return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})


# -- Retry-After parsing ------------------------------------------------------------

@pytest.mark.parametrize("value,expected", [
    ("7", 7.0),
    ("0", 0.0),
    (" 12 ", 12.0),
    ("-5", 0.0),                                             # never negative
    (email.utils.formatdate(WALL + 20, usegmt=True), 20.0),  # HTTP-date form
    (email.utils.formatdate(WALL - 60, usegmt=True), 0.0),   # a date already past
    ("", None), (None, None), ("soon", None), ("nan", None), ("inf", None),
])
def test_retry_after_is_read_in_both_forms(value, expected):
    assert _retry_after_seconds(value, now=WALL) == expected


# -- Retry-After honoured ---------------------------------------------------------

def test_a_short_retry_after_replaces_the_backoff():
    calls = {"address": 0}

    def handler(request):
        if request.url.path == uc.OAUTH_ENDPOINT:
            return _token_ok()
        calls["address"] += 1
        if calls["address"] == 1:
            return httpx.Response(429, headers={"Retry-After": "3"})
        return httpx.Response(200, json=ADDRESS_OK)

    client = _client(handler)
    result = _check(client)
    assert result.available is True and result.method == "usps_api"
    assert client.slept == [3.0]


def test_a_retry_after_given_as_a_date_is_honoured():
    when = email.utils.formatdate(WALL + 5, usegmt=True)
    calls = {"address": 0}

    def handler(request):
        if request.url.path == uc.OAUTH_ENDPOINT:
            return _token_ok()
        calls["address"] += 1
        if calls["address"] == 1:
            return httpx.Response(503, headers={"Retry-After": when})
        return httpx.Response(200, json=ADDRESS_OK)

    client = _client(handler)
    assert _check(client).available is True
    assert client.slept == [5.0]


def test_a_long_retry_after_is_not_waited_out_and_blocks_later_calls():
    clock = FakeClock()
    calls = {"address": 0}

    def handler(request):
        if request.url.path == uc.OAUTH_ENDPOINT:
            return _token_ok()
        calls["address"] += 1
        return httpx.Response(429, headers={"Retry-After": "3600"})

    client = _client(handler, clock=clock)
    first = _check(client)
    assert first.failure_kind == uc.FAILURE_RATE_LIMITED
    assert client.slept == [] and calls["address"] == 1, "slept through a long Retry-After"

    second = _check(client)                                  # inside the hour USPS asked for
    # S-11: a block USPS imposed is not our own budget being spent.
    assert second.failure_kind == uc.FAILURE_RETRY_AFTER_BLOCK
    assert second.available is False and second.method == "usps_error"
    assert calls["address"] == 1, "called USPS again before its Retry-After"

    clock.advance(3601)
    _check(client)
    assert calls["address"] == 2


# -- Backoff: bounded, jittered -------------------------------------------------------

def test_backoff_is_jittered_below_a_doubling_ceiling():
    client = _client(lambda r: _token_ok())
    client._jitter = lambda ceiling: ceiling * 0.5            # lowest the default can draw
    assert [client._backoff(a) for a in range(5)] == [0.5, 1.0, 2.0, 4.0, 4.0]
    client._jitter = lambda ceiling: ceiling * 10             # a misbehaving jitter is capped
    assert [client._backoff(a) for a in range(5)] == [1.0, 2.0, 4.0, 8.0, 8.0]


def test_default_jitter_draws_inside_the_band():
    for ceiling in (1.0, 2.0, 8.0):
        for _ in range(200):
            assert ceiling / 2 <= uc._equal_jitter(ceiling) <= ceiling


def test_retries_stop_at_the_total_wait_cap():
    """A Retry-After within the per-wait cap three times over would exceed the
    total; the client stops rather than sleeping past MAX_TOTAL_WAIT_S."""
    calls = {"address": 0}

    def handler(request):
        if request.url.path == uc.OAUTH_ENDPOINT:
            return _token_ok()
        calls["address"] += 1
        return httpx.Response(503, headers={"Retry-After": str(int(uc.RETRY_AFTER_MAX_S))})

    client = _client(handler)
    result = _check(client)
    assert result.failure_kind == uc.FAILURE_UPSTREAM
    assert sum(client.slept) <= uc.MAX_TOTAL_WAIT_S
    assert calls["address"] == 1 + len(client.slept) <= 1 + uc.MAX_RETRIES


# -- Hourly call budget ---------------------------------------------------------------

def test_the_default_budget_is_the_documented_60_calls_per_hour(monkeypatch):
    monkeypatch.delenv("USPS_CALLS_PER_HOUR", raising=False)
    client = _client(lambda r: _token_ok())
    assert client.address_quota.limit == 60 and client.token_quota.limit == 60
    monkeypatch.setenv("USPS_CALLS_PER_HOUR", "250")
    assert _client(lambda r: _token_ok()).address_quota.limit == 250
    monkeypatch.setenv("USPS_CALLS_PER_HOUR", "not-a-number")
    assert _client(lambda r: _token_ok()).address_quota.limit == 60


def test_calls_beyond_the_budget_are_refused_at_once_without_a_network_call():
    clock = FakeClock()
    calls = {"address": 0}

    def handler(request):
        if request.url.path == uc.OAUTH_ENDPOINT:
            return _token_ok()
        calls["address"] += 1
        return httpx.Response(200, json=ADDRESS_OK)

    client = _client(handler, clock=clock, calls_per_hour=3)
    assert [_check(client).method for _ in range(3)] == ["usps_api"] * 3
    refused = _check(client)
    assert refused.failure_kind == uc.FAILURE_QUOTA_DEFERRED
    assert refused.available is False and refused.method == "usps_error"
    assert refused.dpv_confirmed is False and refused.standardized_street is None
    assert "not a finding about the address" in refused.error
    assert calls["address"] == 3 and client.slept == []
    # Our own budget says nothing about USPS's health.
    assert client.circuit.consecutive_failures == 0 and client.circuit.status == "closed"
    assert client.health()["quota"]["addresses"]["used_in_window"] == 3

    clock.advance(uc.QUOTA_WINDOW_S)                          # the window rolls on
    assert _check(client).method == "usps_api"
    assert calls["address"] == 4


def test_retries_spend_the_budget_too():
    calls = {"address": 0}

    def handler(request):
        if request.url.path == uc.OAUTH_ENDPOINT:
            return _token_ok()
        calls["address"] += 1
        return httpx.Response(500)

    client = _client(handler, clock=FakeClock(), calls_per_hour=2)
    result = _check(client)
    assert calls["address"] == 2
    assert result.failure_kind == uc.FAILURE_QUOTA_DEFERRED


def test_the_token_endpoint_has_its_own_budget():
    clock = FakeClock()
    calls = {"token": 0}

    def handler(request):
        if request.url.path == uc.OAUTH_ENDPOINT:
            calls["token"] += 1
            return httpx.Response(503)
        return httpx.Response(200, json=ADDRESS_OK)

    client = _client(handler, clock=clock, calls_per_hour=2)
    kinds = [_check(client).failure_kind for _ in range(3)]
    assert kinds == [uc.FAILURE_UPSTREAM, uc.FAILURE_UPSTREAM, uc.FAILURE_QUOTA_DEFERRED]
    assert calls["token"] == 2


def test_a_deferred_half_open_probe_frees_the_slot():
    clock = FakeClock()
    client = _client(lambda r: _token_ok(), clock=clock, calls_per_hour=1)
    client.address_quota.block_for(10_000)
    client.circuit.opened_at = clock() - uc.CIRCUIT_COOLDOWN_S - 1   # cooldown over
    assert _check(client).failure_kind == uc.FAILURE_RETRY_AFTER_BLOCK      # S-11
    assert client.circuit._half_open is False, "the probe slot was left taken"


def test_quota_limiter_counts_a_rolling_window():
    clock = FakeClock()
    q = QuotaLimiter(2, window_s=100, clock=clock)
    assert q.try_acquire() and q.try_acquire() and not q.try_acquire()
    assert q.retry_in() == 100
    clock.advance(60)
    assert not q.try_acquire() and q.retry_in() == 40
    clock.advance(40)
    assert q.try_acquire()


# -- F-10: a token response that cannot be used ------------------------------------------

@pytest.mark.parametrize("body", [
    {"access_token": "t", "expires_in": "soon"},
    {"access_token": "t", "expires_in": "NaN"},
    {"access_token": "t", "expires_in": -5},
    {"access_token": "t", "expires_in": True},
    {"access_token": "t", "expires_in": {"seconds": 5}},
    {"access_token": 12345, "expires_in": 3600},
    {"expires_in": 3600},
    ["access_token", "t"],
    "t",
    42,
    None,
])
def test_an_unusable_token_response_is_a_result_not_an_exception(body):
    calls = {"address": 0}

    def handler(request):
        if request.url.path == uc.OAUTH_ENDPOINT:
            return httpx.Response(200, json=body)
        calls["address"] += 1
        return httpx.Response(200, json=ADDRESS_OK)

    client = _client(handler, clock=FakeClock())
    result = _check(client)                                   # must not raise
    assert result.available is False and result.method == "usps_error"
    assert result.failure_kind == uc.FAILURE_TOKEN_INVALID
    assert result.standardized_street is None and calls["address"] == 0
    # Not a credential verdict: no hold, and health does not say so.
    assert client.health()["status"] != "Authentication failed"


def test_a_token_body_that_is_not_json_is_a_result_not_an_exception():
    def handler(request):
        if request.url.path == uc.OAUTH_ENDPOINT:
            return httpx.Response(200, content=b"<html>ok</html>")
        return httpx.Response(200, json=ADDRESS_OK)

    result = _check(_client(handler, clock=FakeClock()))
    assert result.failure_kind == uc.FAILURE_TOKEN_INVALID


@pytest.mark.parametrize("expires_in", [None, "", 0, "0", "3599", 3600.5])
def test_readable_or_absent_expiry_still_gives_a_token(expires_in):
    body = {"access_token": "t"}
    if expires_in is not None:
        body["expires_in"] = expires_in

    def handler(request):
        if request.url.path == uc.OAUTH_ENDPOINT:
            return httpx.Response(200, json=body)
        return httpx.Response(200, json=ADDRESS_OK)

    assert _check(_client(handler, clock=FakeClock())).method == "usps_api"


@pytest.mark.parametrize("body", [
    ["not", "an", "object"],
    {"address": "123 MAIN", "additionalInfo": ["Y"]},
    {"address": {"streetAddress": 5, "ZIPCode": 22150}, "additionalInfo": None},
])
def test_an_odd_address_body_never_raises(body):
    def handler(request):
        if request.url.path == uc.OAUTH_ENDPOINT:
            return _token_ok()
        return httpx.Response(200, json=body)

    result = _check(_client(handler))
    if isinstance(body, list):
        assert result.available is False and result.failure_kind == uc.FAILURE_UPSTREAM
    else:
        # An object USPS answered with, holding nothing usable: never a confirmation.
        assert result.dpv_confirmed is False and result.is_deliverable is False
        assert result.standardized_street is None and result.zip5 is None


# -- unchanged behaviour stays unchanged -------------------------------------------------

def test_a_rejected_credential_is_still_held_and_not_spent_from_the_budget():
    calls = {"token": 0}

    def handler(request):
        calls["token"] += 1
        return httpx.Response(401, json={"error": "invalid_client"})

    client = _client(handler, clock=FakeClock(), calls_per_hour=60)
    kinds = [_check(client).failure_kind for _ in range(5)]
    assert kinds == [uc.FAILURE_CREDENTIALS_REJECTED] * 5
    assert calls["token"] == 1
    assert client.token_quota.snapshot()["used_in_window"] == 1
    assert SECRET not in repr(client.health(include_auth_detail=True))

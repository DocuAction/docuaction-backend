"""USPS call limiter interface and review findings S-10, S-11, S-12 (2026-12-05).

Every response is CONTROLLED (httpx.MockTransport). No test calls USPS and no
test sleeps: waits are recorded, not taken.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest

from app.tefca_registry import usps_client as uc
from app.tefca_registry import usps_quota as uq
from app.tefca_registry.usps_client import USPSClient
from app.tefca_registry.usps_quota import QuotaDecision, QuotaLimiter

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


class Calls:
    """A controlled USPS: counts what reaches each endpoint."""

    def __init__(self, address=None, token=None):
        self.token = 0
        self.address = 0
        self._address = address or (lambda n: httpx.Response(200, json=ADDRESS_OK))
        self._token = token or (lambda n: httpx.Response(
            200, json={"access_token": "t", "expires_in": 3600}))

    def __call__(self, request):
        if request.url.path == uc.OAUTH_ENDPOINT:
            self.token += 1
            return self._token(self.token)
        self.address += 1
        return self._address(self.address)


class FixedLimiter:
    """A limiter that always gives the same decision."""

    mode = "test"

    def __init__(self, decision=None, raises=None):
        self.decision = decision
        self.raises = raises
        self.limit = 1
        self.blocked = []

    async def acquire(self):
        if self.raises:
            raise self.raises
        return self.decision

    async def block(self, seconds):
        self.blocked.append(seconds)

    def snapshot(self):
        return {"mode": self.mode,
                "last_state": getattr(self.decision, "state", None)}


def _client(handler, **kw) -> USPSClient:
    kw.setdefault("environment", "production")
    kw.setdefault("wallclock", lambda: 1_800_000_000.0)
    client = USPSClient(client_id=CLIENT_ID, client_secret=SECRET,
                        transport=httpx.MockTransport(handler), **kw)
    client.slept = []

    async def _sleep(seconds):
        client.slept.append(seconds)

    client._sleep = _sleep
    return client


def _check(client):
    return asyncio.run(client.standardize("123 Main St", city="Springfield", state="VA"))


UNAVAILABLE = QuotaDecision(False, uq.STATE_UNAVAILABLE)
GRANTED = QuotaDecision(True, uq.STATE_GRANTED)


# -- S-11: a block USPS imposed is not "our budget is used" ---------------------------

def test_a_retry_after_block_has_its_own_kind_and_words():
    usps = Calls(address=lambda n: httpx.Response(429, headers={"Retry-After": "1800"}))
    client = _client(usps, clock=FakeClock())
    assert _check(client).failure_kind == uc.FAILURE_RATE_LIMITED       # the call that was told
    blocked = _check(client)
    assert blocked.failure_kind == uc.FAILURE_RETRY_AFTER_BLOCK == "retry_after_block"
    assert "Retry-After" in blocked.error and "budget" not in blocked.error
    assert "about 1800 s" in blocked.error
    assert "not a finding about the address" in blocked.error
    assert blocked.available is False and blocked.method == "usps_error"
    assert blocked.standardized_street is None and blocked.dpv_confirmed is False
    assert usps.address == 1, "called USPS inside the time it asked for"
    assert client.health()["quota"]["addresses"]["retry_after_block"] is True


def test_a_spent_budget_keeps_its_kind_and_words():
    usps = Calls()
    client = _client(usps, clock=FakeClock(), calls_per_hour=1)
    assert _check(client).available is True
    refused = _check(client)
    assert refused.failure_kind == uc.FAILURE_QUOTA_DEFERRED
    assert "call budget for this hour is used" in refused.error
    assert "Retry-After" not in refused.error
    assert client.health()["quota"]["addresses"]["retry_after_block"] is False


def test_a_token_endpoint_retry_after_blocks_token_requests_under_its_own_kind():
    usps = Calls(token=lambda n: httpx.Response(429, headers={"Retry-After": "600"}))
    client = _client(usps, clock=FakeClock())
    assert _check(client).failure_kind == uc.FAILURE_RATE_LIMITED
    again = _check(client)
    assert again.failure_kind == uc.FAILURE_RETRY_AFTER_BLOCK
    assert usps.token == 1 and usps.address == 0


def test_a_block_is_never_kept_longer_than_the_cap():
    clock = FakeClock()
    usps = Calls(address=lambda n: httpx.Response(429, headers={"Retry-After": "31536000"}))
    client = _client(usps, clock=clock)
    _check(client)
    assert client.address_quota.retry_in() == uq.RETRY_AFTER_BLOCK_MAX_S <= 86_400
    clock.advance(uq.RETRY_AFTER_BLOCK_MAX_S + 1)
    _check(client)
    assert usps.address == 2


# -- No answer from the limiter means no call -------------------------------------------

def test_an_unavailable_address_limiter_makes_no_address_call():
    usps = Calls()
    client = _client(usps, address_quota=FixedLimiter(UNAVAILABLE))
    result = _check(client)
    assert result.failure_kind == uc.FAILURE_QUOTA_UNAVAILABLE == "quota_unavailable"
    assert result.available is False and result.method == "usps_error"
    assert result.standardized_street is None and result.zip5 is None
    assert result.dpv_confirmed is False and result.is_deliverable is False
    assert "no USPS call was made" in result.error
    assert "not a finding about the address" in result.error
    assert usps.address == 0 and client.slept == []
    assert client.circuit.consecutive_failures == 0
    assert client.health()["status"].startswith("Call limiter unavailable")


def test_an_unavailable_token_limiter_makes_no_call_at_all():
    usps = Calls()
    client = _client(usps, token_quota=FixedLimiter(UNAVAILABLE))
    assert _check(client).failure_kind == uc.FAILURE_QUOTA_UNAVAILABLE
    assert usps.token == 0 and usps.address == 0


@pytest.mark.parametrize("limiter", [
    FixedLimiter(raises=RuntimeError("host=db.internal password=hunter2")),
    FixedLimiter(decision=True),                       # not a QuotaDecision
    FixedLimiter(decision=None),
    FixedLimiter(decision=QuotaDecision(False, "a_state_nobody_defined")),
])
def test_a_limiter_that_misbehaves_is_no_answer(limiter, caplog):
    usps = Calls()
    client = _client(usps, address_quota=limiter)
    with caplog.at_level("DEBUG"):
        result = _check(client)                        # must not raise
    assert result.failure_kind == uc.FAILURE_QUOTA_UNAVAILABLE
    assert usps.address == 0
    assert "hunter2" not in caplog.text and "db.internal" not in caplog.text
    assert "hunter2" not in (result.error or "")


@pytest.mark.parametrize("where", ["address", "token"])
@pytest.mark.parametrize("decision,kind", [
    (UNAVAILABLE, "quota_unavailable"),
    (QuotaDecision(False, uq.STATE_RETRY_AFTER, 120.0), "retry_after_block"),
    (QuotaDecision(False, uq.STATE_BUDGET_USED, 120.0), "quota_deferred"),
])
def test_a_refused_half_open_probe_frees_the_slot_and_is_not_a_failure(where, decision, kind):
    clock = FakeClock()
    usps = Calls()
    client = _client(usps, clock=clock, **{f"{where}_quota": FixedLimiter(decision)})
    client.circuit.opened_at = clock() - uc.CIRCUIT_COOLDOWN_S - 1          # cooldown over
    result = _check(client)
    assert result.failure_kind == kind
    assert client.circuit._half_open is False, "the probe slot was left taken"
    assert client.circuit.consecutive_failures == 0
    assert usps.address == 0
    assert client.circuit.allows_request() is True, "the next call could not probe"


def test_a_block_that_cannot_be_recorded_does_not_raise():
    class Broken(FixedLimiter):
        async def block(self, seconds):
            raise RuntimeError("down")

    usps = Calls(address=lambda n: httpx.Response(429, headers={"Retry-After": "3600"}))
    result = _check(_client(usps, address_quota=Broken(GRANTED)))
    assert result.failure_kind == uc.FAILURE_RATE_LIMITED


# -- One process, many tasks -------------------------------------------------------------

def test_concurrent_checks_in_one_process_never_exceed_the_budget():
    usps = Calls()
    client = _client(usps, clock=FakeClock(), calls_per_hour=20)

    async def run():
        return await asyncio.gather(*[
            client.standardize(f"{i} Main St", city="Springfield", state="VA")
            for i in range(50)])

    results = asyncio.run(run())
    assert usps.address == 20
    assert sum(r.available for r in results) == 20
    assert {r.failure_kind for r in results if not r.available} == {uc.FAILURE_QUOTA_DEFERRED}
    snap = client.address_quota.snapshot()
    assert snap["mode"] == "memory" and snap["shared_across_workers"] is False
    assert snap["decisions"]["granted"] == 20 and snap["decisions"]["budget_used"] == 30


def test_the_memory_limiter_says_why_it_refused():
    clock = FakeClock()
    q = QuotaLimiter(1, window_s=100, clock=clock)
    assert asyncio.run(q.acquire()) == QuotaDecision(True, "granted", 0.0)
    assert asyncio.run(q.acquire()) == QuotaDecision(False, "budget_used", 100.0)
    asyncio.run(q.block(30))
    assert asyncio.run(q.acquire()) == QuotaDecision(False, "retry_after_block", 30.0)
    clock.advance(100)
    assert asyncio.run(q.acquire()).granted is True


# -- S-10: the in-request wait is configurable and small by default ---------------------

def test_the_default_in_request_wait_is_eight_seconds(monkeypatch):
    monkeypatch.delenv("USPS_MAX_TOTAL_WAIT_S", raising=False)
    assert _client(Calls()).max_total_wait_s == uc.MAX_TOTAL_WAIT_S == 8.0


@pytest.mark.parametrize("value,expected", [
    ("3", 3.0), ("0", 0.0), ("30", 30.0), ("600", 30.0),        # never above the ceiling
    ("-1", 8.0), ("nan", 8.0), ("inf", 8.0), ("soon", 8.0), ("", 8.0),
])
def test_the_in_request_wait_is_read_from_the_environment(monkeypatch, value, expected):
    monkeypatch.setenv("USPS_MAX_TOTAL_WAIT_S", value)
    assert _client(Calls()).max_total_wait_s == expected


def test_three_backoffs_still_fit_in_the_default_wait():
    usps = Calls(address=lambda n: httpx.Response(503))
    client = _client(usps)
    client._jitter = lambda ceiling: ceiling                    # the longest draws
    assert _check(client).failure_kind == uc.FAILURE_UPSTREAM
    assert client.slept == [1.0, 2.0, 4.0] and usps.address == 4


def test_a_retry_after_longer_than_the_wait_is_not_slept_and_blocks_later_calls():
    usps = Calls(address=lambda n: httpx.Response(503, headers={"Retry-After": "20"}))
    client = _client(usps, clock=FakeClock())                   # default 8 s; 20 s < RETRY_AFTER_MAX_S
    assert _check(client).failure_kind == uc.FAILURE_UPSTREAM
    assert client.slept == [] and usps.address == 1
    assert _check(client).failure_kind == uc.FAILURE_RETRY_AFTER_BLOCK
    assert usps.address == 1


def test_a_zero_wait_never_sleeps_and_never_retries():
    usps = Calls(address=lambda n: httpx.Response(503))
    client = _client(usps, max_total_wait_s=0)
    assert _check(client).failure_kind == uc.FAILURE_UPSTREAM
    assert client.slept == [] and usps.address == 1


# -- S-12 ---------------------------------------------------------------------------------

@pytest.mark.parametrize("expires_in", [False, True])
def test_a_boolean_expiry_is_unreadable_not_absent(expires_in):
    assert USPSClient._expires_in({"expires_in": expires_in}) is None
    usps = Calls(token=lambda n: httpx.Response(
        200, json={"access_token": "t", "expires_in": expires_in}))
    result = _check(_client(usps, clock=FakeClock()))
    assert result.failure_kind == uc.FAILURE_TOKEN_INVALID and usps.address == 0


@pytest.mark.parametrize("payload", [{}, {"expires_in": None}, {"expires_in": ""},
                                     {"expires_in": 0}, {"expires_in": "0"}])
def test_an_absent_expiry_still_defaults_to_an_hour(payload):
    assert USPSClient._expires_in(payload) == 3600.0

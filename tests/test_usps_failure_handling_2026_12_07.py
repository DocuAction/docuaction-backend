"""USPS client: findings from the review of backend PR #285. No network."""
import asyncio

import httpx
import pytest

from app.tefca_registry import usps_client as uc
from app.tefca_registry.usps_client import USPSClient
from app.tefca_registry.usps_quota import PostgresQuotaLimiter

OK = {"address": {"streetAddress": "123 N MAIN ST", "city": "SPRINGFIELD", "state": "VA",
                  "ZIPCode": "22150"}, "additionalInfo": {"DPVConfirmation": "Y"}}


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Store:
    def __init__(self, answer=None):
        self.blocks = []
        self.answer = answer or {"granted": True, "used": 1}

    async def acquire(self, product, limit, window_s):
        return self.answer

    async def block(self, product, seconds):
        self.blocks.append(seconds)


def _client(address, **kw):
    calls = {"token": 0, "address": 0}

    def handler(request):
        if request.url.path == uc.OAUTH_ENDPOINT:
            calls["token"] += 1
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        calls["address"] += 1
        return address(calls["address"])

    client = USPSClient(client_id="id", client_secret="secret", environment="production",
                        transport=httpx.MockTransport(handler), **kw)

    async def _sleep(seconds):
        return None

    client._sleep = _sleep
    return client, calls


def _check(client):
    return asyncio.run(client.standardize("123 Main St", city="Springfield", state="VA"))


@pytest.mark.parametrize("body", [{}, {"address": "123 Main"}, {"address": []}, {"address": {}},
                                  {"address": {"streetAddress": "  "}}])
def test_a_200_without_an_address_is_a_failure_not_an_observation(body):
    client, _ = _client(lambda n: httpx.Response(200, json=body))
    result = _check(client)
    assert result.available is False and result.failure_kind == uc.FAILURE_UPSTREAM
    assert result.standardized_street is None


def test_a_deadline_before_anything_is_sent_does_not_charge_the_breaker():
    client, calls = _client(lambda n: httpx.Response(200, json=OK), check_deadline_s=1)
    charged = []
    client.circuit.record_failure = lambda: charged.append(True)

    async def slow_token():
        await asyncio.sleep(30)

    client._token_or_refusal = slow_token
    result = _check(client)
    assert result.failure_kind == uc.FAILURE_DEADLINE_EXCEEDED
    assert charged == [] and calls == {"token": 0, "address": 0}


def test_a_deadline_after_a_request_was_sent_still_charges_the_breaker():
    client, _ = _client(lambda n: httpx.Response(200, json=OK), check_deadline_s=1)
    charged = []
    client.circuit.record_failure = lambda: charged.append(True)

    async def hang(*args, **kwargs):
        await asyncio.sleep(30)

    client._http.get = hang
    assert _check(client).failure_kind == uc.FAILURE_DEADLINE_EXCEEDED
    assert charged == [True]


def test_a_short_retry_after_is_published_to_the_other_workers():
    store, clock = Store(), Clock()
    client, calls = _client(
        lambda n: httpx.Response(429, headers={"Retry-After": "3"}) if n == 1
        else httpx.Response(200, json=OK),
        address_quota=PostgresQuotaLimiter("addresses", 60, store=store, clock=clock),
        token_quota=PostgresQuotaLimiter("oauth", 60, store=Store(), clock=clock))
    assert _check(client).available is True          # not refused by its own block
    assert store.blocks == [3.0] and calls["address"] == 2


def test_the_reported_retry_wait_counts_down():
    clock = Clock()
    limiter = PostgresQuotaLimiter(
        "addresses", 60, clock=clock,
        store=Store({"granted": False, "blocked_s": 0, "oldest_leaves_s": 100}))
    asyncio.run(limiter.acquire())
    assert limiter.snapshot()["retry_in_s"] == 100
    clock.t += 40
    assert limiter.snapshot()["retry_in_s"] == 60


@pytest.mark.parametrize("header", ["１２", "٣"])
def test_non_ascii_digits_are_not_a_retry_after(header):
    assert uc._retry_after_seconds(header, now=0.0) is None


@pytest.mark.parametrize("header", ["1e0", "+5", "1_0", "5."])
def test_only_plain_digits_are_a_retry_after_number(header):
    assert uc._retry_after_seconds(header, now=0.0) is None


def test_a_slow_publish_reports_the_rate_limit_not_a_deadline():
    clock = Clock()

    class SlowStore(Store):
        async def block(self, product, seconds):
            self.blocks.append(seconds)
            clock.t += 0.3

    store = SlowStore()
    client, calls = _client(
        lambda n: httpx.Response(429, headers={"Retry-After": "3"}), clock=clock,
        check_deadline_s=3.2,
        address_quota=PostgresQuotaLimiter("addresses", 60, store=store, clock=clock),
        token_quota=PostgresQuotaLimiter("oauth", 60, store=Store(), clock=clock))
    result = _check(client)
    assert result.failure_kind == uc.FAILURE_RATE_LIMITED and calls["address"] == 1
    assert client.address_quota.snapshot()["retry_after_block"] is True


def test_the_reported_wait_is_measured_from_the_stores_answer():
    clock = Clock()

    class LateStore(Store):
        async def acquire(self, product, limit, window_s):
            clock.t += 2
            return {"granted": False, "blocked_s": 1}

    limiter = PostgresQuotaLimiter("addresses", 60, store=LateStore(), clock=clock)
    asyncio.run(limiter.acquire())
    assert limiter.snapshot()["retry_in_s"] == 1

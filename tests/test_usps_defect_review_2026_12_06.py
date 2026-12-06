"""Regression tests for the backend defect review of 2026-12-06 (D-02, D-08).

Every USPS response is CONTROLLED (httpx.MockTransport). No test calls USPS.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest

from app.tefca_registry import usps_client as uc
from app.tefca_registry.usps_client import USPSClient
from app.tefca_registry.usps_quota import PostgresQuotaLimiter, QuotaDecision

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


# -- D-02: a cancelled half-open probe must give the probe slot back -----------------------

@pytest.mark.parametrize("hang", ["token", "address"])
def test_a_cancelled_half_open_probe_frees_the_slot(hang):
    """The circuit is open and its cooldown is over, so the next call is the
    one probe. The task running it is cancelled from outside while USPS has
    not answered. The next call must be allowed to probe; before the fix the
    slot stayed taken and every later call was `circuit_open` until restart."""
    clock = FakeClock()
    state = {"hang": True, "address": 0}

    async def handler(request):
        is_token = request.url.path == uc.OAUTH_ENDPOINT
        if state["hang"] and ((hang == "token") == is_token):
            await asyncio.sleep(60)
        if is_token:
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        state["address"] += 1
        return httpx.Response(200, json=ADDRESS_OK)

    client = USPSClient(client_id="consumer-key-do-not-echo-123",
                        client_secret="client-secret-do-not-log-xyz789",
                        environment="production", transport=httpx.MockTransport(handler),
                        clock=clock, check_deadline_s=120, timeout_s=120)
    client.circuit.opened_at = clock() - uc.CIRCUIT_COOLDOWN_S - 1      # open, cooldown over

    async def run():
        probe = asyncio.create_task(
            client.standardize("123 Main St", city="Springfield", state="VA"))
        await asyncio.sleep(0.2)                       # the probe is now waiting on USPS
        assert client.circuit._half_open is True
        probe.cancel()
        with pytest.raises(asyncio.CancelledError):    # the cancellation still propagates
            await probe
        after_cancel = client.circuit._half_open
        state["hang"] = False
        clock.advance(uc.CIRCUIT_COOLDOWN_S + 1)       # a later call, after another cooldown
        return after_cancel, await client.standardize(
            "123 Main St", city="Springfield", state="VA")

    after_cancel, following = asyncio.run(run())
    assert after_cancel is False, "the cancelled probe kept the half-open slot"
    assert following.failure_kind != uc.FAILURE_CIRCUIT_OPEN
    assert following.available is True and following.method == "usps_api"
    assert client.circuit.status == "closed"
    # The cancellation was not a verdict on USPS either way.
    assert client.circuit.consecutive_failures == 0


def test_a_cancelled_call_on_a_closed_circuit_changes_nothing():
    async def handler(request):
        await asyncio.sleep(60)

    client = USPSClient(client_id="k", client_secret="s", environment="production",
                        transport=httpx.MockTransport(handler), check_deadline_s=120)

    async def run():
        task = asyncio.create_task(client.standardize("1 Main St", city="X", state="VA"))
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert client.circuit.status == "closed" and client.circuit.consecutive_failures == 0
    assert client.circuit._half_open is False


# -- D-08: `granted` that is not a boolean is no answer ---------------------------------------

@pytest.mark.parametrize("value", [1, "true", "yes", [True], {"ok": True}, 0, "", None, 2.0])
def test_a_granted_value_that_is_not_a_boolean_is_limiter_unavailable(value):
    """Before the fix a truthy non-boolean was reported as `budget_used`: a
    refusal either way, but the wrong reason, and it hid a broken store."""
    class Store:
        async def acquire(self, product, limit, window_s):
            return {"granted": value, "used": 3, "blocked_s": 0.0, "oldest_leaves_s": 50.0}

        async def block(self, product, seconds):
            return None

    limiter = PostgresQuotaLimiter("addresses", 60, store=Store(), clock=FakeClock())
    decision = asyncio.run(limiter.acquire())
    assert decision == QuotaDecision(False, "limiter_unavailable", 0.0)
    snap = limiter.snapshot()
    assert snap["decisions"]["budget_used"] == 0 and snap["decisions"]["granted"] == 0
    assert snap["unavailable_reasons"]["other"] == 1 and snap["last_error"] == "TypeError"


@pytest.mark.parametrize("value,state", [(True, "granted"), (False, "budget_used")])
def test_a_boolean_granted_value_still_means_what_it_says(value, state):
    class Store:
        async def acquire(self, product, limit, window_s):
            return {"granted": value, "used": 3, "blocked_s": 0.0, "oldest_leaves_s": 50.0}

    limiter = PostgresQuotaLimiter("addresses", 60, store=Store(), clock=FakeClock())
    assert asyncio.run(limiter.acquire()).state == state

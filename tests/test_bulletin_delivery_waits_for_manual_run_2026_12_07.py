"""A manual run in progress at 00:01 must not cancel the day's e-mail.

Production, 13 October 2026: a manual run that e-mails nothing was still going
when the scheduled delivery fired. The scheduler read "already_running" as
success, and no e-mail was attempted that day.

No database and no e-mail: the engine's real in-process guard is used, the body
of the cycle is a stand-in that counts sends, and `sleep` advances a fake clock
so the guard expires as it would in service.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.bulletin_intelligence import engine, scheduler

pytestmark = pytest.mark.regression

START = datetime(2026, 12, 8, 5, 1, tzinfo=timezone.utc)  # Tuesday 00:01 ET


class _Clock(datetime):
    instant = START

    @classmethod
    def now(cls, tz=None):
        return cls.instant.astimezone(tz) if tz else cls.instant.replace(tzinfo=None)


@pytest.fixture
def harness(monkeypatch):
    h = SimpleNamespace(sends=0, cycles=0, sleeps=[], alerts=[], failures=0)
    monkeypatch.setattr(_Clock, "instant", START)
    monkeypatch.setattr(engine, "datetime", _Clock)
    monkeypatch.setattr(engine, "_running_cycles", {})
    monkeypatch.setattr(engine, "_delivering_cycles", {})

    async def _cycle(agency, agency_id, auto_deliver, *_args):
        h.cycles += 1
        if h.failures:
            h.failures -= 1
            raise RuntimeError("synthetic failure")
        h.sends += int(auto_deliver)
        return {"in_briefing": 3, "status": "delivered",
                "delivery": {"status": "delivered"} if auto_deliver else {}}

    async def _sleep(seconds):
        h.sleeps.append(seconds)
        _Clock.instant += timedelta(seconds=seconds)

    async def _alert(subject, body, *, reason_key=""):
        h.alerts.append(body)

    monkeypatch.setattr(engine, "_run_daily_cycle", _cycle)
    monkeypatch.setattr(scheduler, "asyncio", SimpleNamespace(sleep=_sleep))
    monkeypatch.setattr(scheduler, "send_alert", _alert)
    return h


def _hold_guard(*, delivering, started=START - timedelta(seconds=1)):
    engine._running_cycles["fcc"] = started.timestamp()
    engine._delivering_cycles["fcc"] = delivering


async def _deliver(auto_deliver=True):
    return await scheduler._run_cycle_with_retry(
        "fcc", label="weekday delivery", auto_deliver=auto_deliver, lookback_hours=24)


async def test_delivery_waits_out_a_manual_run_and_sends_once(harness):
    _hold_guard(delivering=False)
    await _deliver()
    assert harness.sends == 1 and harness.cycles == 1 and harness.alerts == []


async def test_waiting_does_not_use_up_the_retries(harness):
    _hold_guard(delivering=False)
    harness.failures = scheduler.MAX_CYCLE_ATTEMPTS - 1
    await _deliver()
    assert harness.sends == 1 and harness.cycles == scheduler.MAX_CYCLE_ATTEMPTS


async def test_a_running_cycle_that_sends_is_left_alone(harness):
    _hold_guard(delivering=True)
    result = await _deliver()
    assert result["status"] == "already_running"
    assert harness.sends == 0 and harness.sleeps == [] and harness.alerts == []


async def test_a_preview_does_not_wait(harness):
    _hold_guard(delivering=False)
    await _deliver(auto_deliver=False)
    assert harness.cycles == 0 and harness.sleeps == []


async def test_a_guard_that_never_clears_is_bounded_and_alerted(harness):
    _hold_guard(delivering=False, started=START + timedelta(days=1))
    await _deliver()
    assert harness.sends == 0
    assert len(harness.sleeps) == scheduler.MAX_GUARD_WAITS
    assert len(harness.alerts) == 1 and "still running" in harness.alerts[0]


async def test_a_finished_older_cycle_does_not_release_a_newer_guard(harness, monkeypatch):
    async def _overtaken(*_args):
        _hold_guard(delivering=True, started=START + timedelta(seconds=200))
        return {"in_briefing": 1, "status": "delivered"}

    monkeypatch.setattr(engine, "_run_daily_cycle", _overtaken)
    await engine.run_daily_cycle("fcc")
    assert "fcc" in engine._running_cycles and engine._delivering_cycles["fcc"] is True


def test_the_waits_outlast_the_guard():
    assert scheduler.MAX_GUARD_WAITS * scheduler.RETRY_BACKOFF_S > engine.CYCLE_LOCK_TTL

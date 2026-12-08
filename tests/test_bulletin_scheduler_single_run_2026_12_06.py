"""FCC Bulletin: a scheduled delivery runs once.

Directive v3.5: "Verify that scheduled jobs do not execute twice."

The Bulletin scheduler runs inside the API process, so every container and
every worker process has one. These tests hold the rules that keep a second
scheduler, a restart or a date mismatch from generating or e-mailing a second
bulletin:

  * two schedulers firing together produce one generation and one delivery;
  * a restart after the delivery does not deliver again, including when the
    process died between the send and the save, and when memory was not
    restored;
  * a restart before the delivery delivers once;
  * "today" is the Eastern-time date, at 23:30 ET, at 00:01 ET and across both
    daylight-saving changes, whatever the container's own clock is set to;
  * a failed send is not treated as delivered and is not re-sent automatically;
  * what happens when the lock or the store cannot be reached.

NEEDS A DATABASE for everything below the "pure" section: each of those tests
takes the `store` fixture and skips without one, so this file must be in the
`isolation-postgres` list. Collection and delivery are stubbed: synthetic
articles, and a mock transport in place of the mail provider. No feed is
fetched and no e-mail leaves the process. A "second process" is simulated by
clearing the in-process guards, which is all a second process differs by.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import text

from app.bulletin_intelligence import scheduler
from bulletin_regression_support_2026_12_06 import (  # noqa: F401  (fixtures)
    bulletin_state, cycle, install_mock_transport, make_article, make_briefing)
from test_bulletin_store_db_2026_12_06 import store  # noqa: F401  (fixture)

pytestmark = pytest.mark.usefixtures("no_outbound_network")

ET = ZoneInfo("America/New_York")
UTC = timezone.utc
MAIL = "api.sendgrid.com/v3/mail/send"


# ── Pure: no database ────────────────────────────────────────────────────────
@pytest.mark.parametrize("utc,expected", [
    # 23:30 ET on 8 December is already 9 December in UTC.
    (datetime(2026, 12, 9, 4, 30, tzinfo=UTC), date(2026, 12, 8)),
    (datetime(2026, 12, 9, 5, 1, tzinfo=UTC), date(2026, 12, 9)),      # 00:01 ET
    (datetime(2026, 12, 9, 4, 59, 59, tzinfo=UTC), date(2026, 12, 8)),
    # Spring forward, 8 March 2026: the ET day is 23 hours long.
    (datetime(2026, 3, 8, 5, 1, tzinfo=UTC), date(2026, 3, 8)),        # 00:01 EST
    (datetime(2026, 3, 9, 3, 30, tzinfo=UTC), date(2026, 3, 8)),       # 23:30 EDT
    (datetime(2026, 3, 9, 4, 1, tzinfo=UTC), date(2026, 3, 9)),        # 00:01 EDT
    # Fall back, 1 November 2026: the ET day is 25 hours long.
    (datetime(2026, 11, 1, 4, 1, tzinfo=UTC), date(2026, 11, 1)),      # 00:01 EDT
    (datetime(2026, 11, 2, 4, 30, tzinfo=UTC), date(2026, 11, 1)),     # 23:30 EST
    (datetime(2026, 11, 2, 5, 1, tzinfo=UTC), date(2026, 11, 2)),      # 00:01 EST
])
def test_the_delivery_date_is_the_eastern_date(utc, expected):
    assert scheduler.et_date(utc) == expected
    assert scheduler.et_date(utc.isoformat()) == expected
    assert scheduler.et_date(utc.astimezone(ET)) == expected


@pytest.mark.parametrize("day,hours", [
    (date(2026, 12, 8), 24), (date(2026, 3, 8), 23), (date(2026, 11, 1), 25)])
def test_the_eastern_day_window_follows_daylight_saving(day, hours):
    start, end = scheduler.et_day_bounds_utc(day)
    assert start.tzinfo is not None and start.astimezone(ET).date() == day
    assert (start.astimezone(ET).hour, start.astimezone(ET).minute) == (0, 0)
    assert end - start == timedelta(hours=hours)


def test_a_value_that_is_not_a_time_has_no_delivery_date():
    assert scheduler.et_date("") is None
    assert scheduler.et_date("not a time") is None
    assert scheduler.et_date(None) is None


def test_the_lock_key_is_stable_and_distinct_per_agency_date_and_kind():
    key = scheduler.single_run_key("delivery", "fcc", date(2026, 12, 8))
    assert key == scheduler.single_run_key("delivery", "fcc", date(2026, 12, 8))
    assert -(2 ** 63) <= key < 2 ** 63, "fits a PostgreSQL bigint"
    others = {scheduler.single_run_key("delivery", "fcc", date(2026, 12, 9)),
              scheduler.single_run_key("delivery", "soa", date(2026, 12, 8)),
              scheduler.single_run_key("preview", "fcc", date(2026, 12, 8))}
    assert key not in others and len(others) == 3


_REAL_SEND_ALERT = scheduler.send_alert


# ── Database-backed ──────────────────────────────────────────────────────────
class _NoMemory(dict):
    """The in-process cycle guard as a second process sees it: empty."""

    def get(self, key, default=None):
        return default

    def __setitem__(self, key, value):
        pass


@pytest.fixture
def live(store, cycle, monkeypatch):
    """One synthetic agency, the real cycle and store, a counted mail stub."""
    engine = store.engine
    only = {store.agency_id: engine._agencies[store.agency_id]}
    engine._agencies.clear()
    engine._agencies.update(only)
    monkeypatch.setattr(engine, "SENDGRID_KEY", "synthetic-key")
    monkeypatch.setattr(scheduler, "RETRY_BACKOFF_S", 0)
    monkeypatch.setattr(scheduler, "RUN_HOUR", 0)
    monkeypatch.setattr(scheduler, "RUN_MINUTE", 0)
    monkeypatch.setattr(scheduler, "_alerted", set())
    monkeypatch.setattr(scheduler, "_todays_delivery_plan",
                        lambda now_et: ("weekday catch-up", 24))
    h = SimpleNamespace(store=store, engine=engine, agency=store.agency_id, alerts=[],
                        cycle=cycle, mail_status=200)

    async def _alert(subject, body, *, reason_key=""):
        h.alerts.append((subject, body, reason_key))

    monkeypatch.setattr(scheduler, "send_alert", _alert)

    def _handler(request):
        if MAIL in str(request.url):
            return httpx.Response(h.mail_status)
        return httpx.Response(200)

    # The `cycle` fixture already routed httpx through its own mock. Put the real
    # class back first, or that earlier transport would keep answering.
    monkeypatch.setattr(httpx, "AsyncClient", httpx.AsyncClient.__mro__[1])
    assert httpx.AsyncClient.__module__.startswith("httpx")
    h.http = install_mock_transport(monkeypatch, _handler)
    cycle.sources = {"rss": [make_article(engine, n, agency_id=h.agency) for n in (1, 2, 3)]}
    h.sends = lambda: h.http.count(MAIL)

    async def _restart(hydrate=True):
        """What a new process starts with: empty memory, then the stored rows."""
        engine._articles.clear()
        engine._briefings.clear()
        engine._running_cycles.clear()
        scheduler._alerted.clear()
        if hydrate:
            await engine.hydrate_from_store()
        cycle.sources = {"rss": [make_article(engine, n, agency_id=h.agency)
                                 for n in (1, 2, 3)]}

    h.restart = _restart

    async def _briefings():
        rows = await store.rows("bulletin_briefings", "data")
        return [json.loads(r[0]) for r in rows]

    h.briefings = _briefings
    return h


async def test_two_schedulers_firing_together_generate_and_deliver_once(live, monkeypatch):
    monkeypatch.setattr(live.engine, "_running_cycles", _NoMemory())
    await asyncio.gather(scheduler._job_weekday(), scheduler._job_weekday())
    assert live.sends() == 1
    stored = await live.briefings()
    assert len(stored) == 1 and stored[0]["delivered_at"]


async def test_a_second_fire_after_the_first_finished_does_not_deliver_again(live):
    await scheduler._job_weekday()
    await live.restart(hydrate=False)          # another process, nothing in memory
    await asyncio.sleep(1.1)
    await scheduler._job_weekday()
    assert live.sends() == 1


async def test_restart_after_delivery_does_not_deliver_again(live):
    await scheduler._job_weekday()
    assert live.sends() == 1
    await live.restart(hydrate=True)
    await scheduler.ensure_todays_briefing(source="startup")
    await scheduler.ensure_todays_briefing(source="watchdog")
    assert live.sends() == 1
    assert len(await live.briefings()) == 1


async def test_restart_after_delivery_with_memory_not_restored_does_not_deliver_again(live):
    """The store answered at delivery time but the new process did not hydrate."""
    await scheduler._job_weekday()
    await live.restart(hydrate=False)
    await scheduler.ensure_todays_briefing(source="startup")
    assert live.sends() == 1


async def test_a_process_killed_between_the_send_and_the_save_does_not_deliver_again(
        live, monkeypatch):
    real_save = live.store.store.save_briefing

    async def _killed(briefing):
        return False                            # the row never reached the database

    monkeypatch.setattr(live.store.store, "save_briefing", _killed)
    await scheduler._job_weekday()
    assert live.sends() == 1 and await live.briefings() == []
    monkeypatch.setattr(live.store.store, "save_briefing", real_save)

    await live.restart(hydrate=True)
    await scheduler.ensure_todays_briefing(source="startup")
    assert live.sends() == 1, "the delivery claim outlives the lost briefing row"


async def test_restart_before_delivery_delivers_exactly_once(live):
    await live.restart(hydrate=True)
    await scheduler.ensure_todays_briefing(source="startup")
    assert live.sends() == 1
    await scheduler.ensure_todays_briefing(source="watchdog")
    await live.restart(hydrate=False)
    await scheduler.ensure_todays_briefing(source="startup")
    assert live.sends() == 1
    stored = await live.briefings()
    assert len(stored) == 1 and stored[0]["delivered_at"]


async def test_two_catch_ups_running_together_deliver_once(live, monkeypatch):
    monkeypatch.setattr(live.engine, "_running_cycles", _NoMemory())
    await asyncio.gather(scheduler.ensure_todays_briefing(source="startup"),
                         scheduler.ensure_todays_briefing(source="watchdog"))
    assert live.sends() == 1


async def test_the_claim_records_what_happened(live):
    await scheduler._job_weekday()
    today = scheduler.et_date(datetime.now(UTC)).isoformat()
    rows = await live.store.rows("bulletin_delivery_log",
                                 "id, briefing_id, sent_by, result")
    assert len(rows) == 1
    row_id, briefing_id, sent_by, result = rows[0]
    assert row_id == f"scheduled:{live.agency}:{today}"
    assert (sent_by, result) == ("scheduler", "delivered")
    assert briefing_id == (await live.briefings())[0]["briefing_id"]


async def test_a_failed_send_is_not_recorded_as_delivered_and_is_not_resent(live):
    live.mail_status = 500
    await scheduler._job_weekday()
    assert live.sends() == 1, "one attempt, not three regenerated cycles"
    stored = await live.briefings()
    assert len(stored) == 1 and stored[0]["delivered_at"] == ""
    assert (await live.store.rows("bulletin_delivery_log", "result")) == [("error",)]
    assert len(live.alerts) == 1
    subject, body, _key = live.alerts[0]
    assert "NOT" in subject.upper() or "FAILED" in subject.upper()
    assert stored[0]["briefing_id"] in body and "/send/" in body

    live.mail_status = 200
    await live.restart(hydrate=True)
    await scheduler.ensure_todays_briefing(source="watchdog")
    await scheduler._job_weekday()
    assert live.sends() == 1, "an operator re-sends; the scheduler does not"


async def test_an_operator_can_still_send_after_a_failed_scheduled_send(live):
    live.mail_status = 500
    await scheduler._job_weekday()
    live.mail_status = 200
    briefing_id = (await live.briefings())[0]["briefing_id"]
    result = await live.engine.send_briefing_email(briefing_id)
    assert result["status"] == "delivered" and live.sends() == 2


async def test_an_operator_run_with_delivery_is_not_blocked_by_the_claim(live):
    await scheduler._job_weekday()
    await asyncio.sleep(1.1)                    # briefing ids are minted to the second
    result = await live.engine.run_daily_cycle(live.agency, auto_deliver=True)
    assert result["delivery"]["status"] == "delivered"
    assert live.sends() == 2


async def test_a_fire_while_another_instance_holds_the_lock_does_nothing(live):
    key = scheduler.single_run_key("delivery", live.agency, scheduler.et_date(datetime.now(UTC)))
    other = await live.store.store.acquire_run_lock(key)      # a second database session
    assert other is not None
    try:
        assert await live.store.store.acquire_run_lock(key) is None
        await scheduler._job_weekday()
        await scheduler.ensure_todays_briefing(source="watchdog")
        assert live.sends() == 0 and await live.briefings() == []
        assert live.alerts == [], "another instance working is not a fault"
    finally:
        await live.store.store.release_run_lock(other, key)
    await scheduler.ensure_todays_briefing(source="watchdog")
    assert live.sends() == 1, "the lock is released, so the missed run is healed once"


async def test_the_lock_is_released_after_a_run_and_after_a_failure(live, monkeypatch):
    key = scheduler.single_run_key("delivery", live.agency, scheduler.et_date(datetime.now(UTC)))

    async def _free():
        conn = await live.store.store.acquire_run_lock(key)
        await live.store.store.release_run_lock(conn, key)
        return conn is not None

    async def _boom(**_kwargs):
        raise RuntimeError("synthetic cycle failure")

    real = live.engine.run_daily_cycle
    monkeypatch.setattr(live.engine, "run_daily_cycle", _boom)
    await scheduler._job_weekday()
    assert await _free() is True
    monkeypatch.setattr(live.engine, "run_daily_cycle", real)
    await scheduler._job_weekday()
    assert await _free() is True and live.sends() == 1


async def test_sunday_preview_runs_once_and_sends_nothing(live, monkeypatch):
    monkeypatch.setattr(live.engine, "_running_cycles", _NoMemory())
    await asyncio.gather(scheduler._job_preview(), scheduler._job_preview())
    assert live.sends() == 0
    assert len(await live.briefings()) == 1
    assert await live.store.rows("bulletin_delivery_log", "id") == []


# ── Store or lock unavailable ────────────────────────────────────────────────
def _database_down(live, monkeypatch):
    """Every store call fails, as with an unreachable database."""
    def _refused():
        raise ConnectionError("synthetic: database unreachable")

    async def _no_lock(_key):
        raise live.store.store.StoreUnavailable("synthetic: database unreachable")

    monkeypatch.setattr(live.store.store, "async_session_maker", _refused)
    monkeypatch.setattr(live.store.store, "acquire_run_lock", _no_lock)


async def test_two_sessions_racing_the_claim_have_exactly_one_winner(store):
    slot = "2026-12-08"
    results = await asyncio.gather(*[
        store.store.claim_scheduled_delivery(store.agency_id, slot, f"briefing-{n}")
        for n in range(6)])
    assert sorted(results) == [False] * 5 + [True]
    rows = await store.rows("bulletin_delivery_log", "id, result, sent_by")
    assert rows == [(f"scheduled:{store.agency_id}:{slot}", "started", "scheduler")]
    assert await store.store.claim_scheduled_delivery(store.agency_id, "2026-12-09", "b") is True
    claim = await store.store.scheduled_delivery_claim(store.agency_id, slot)
    assert claim["result"] == "started" and claim["briefing_id"].startswith("briefing-")
    assert await store.store.scheduled_delivery_claim(store.agency_id, "2026-12-10") is None


async def test_a_refused_claim_still_saves_the_briefing_and_sends_nothing(live):
    today = scheduler.et_date(datetime.now(UTC)).isoformat()
    assert await live.store.store.claim_scheduled_delivery(live.agency, today, "other-instance")
    result = await live.engine.run_daily_cycle(
        live.agency, auto_deliver=True, scheduled_slot=today, send_if_claim_unavailable=True)
    assert result["delivery"]["status"] == "skipped_duplicate"
    assert live.sends() == 0
    stored = await live.briefings()
    assert len(stored) == 1 and stored[0]["delivered_at"] == ""
    assert stored[0]["briefing_id"] == result["briefing_id"]


async def test_the_claim_is_committed_before_the_send_and_the_briefing_before_both(live):
    seen = {}
    real = live.engine.deliver_briefing
    today = scheduler.et_date(datetime.now(UTC)).isoformat()

    async def _watching(agency, html, briefing_date):
        seen["claim"] = await live.store.store.scheduled_delivery_claim(live.agency, today)
        seen["briefings"] = await live.briefings()
        return await real(agency, html, briefing_date)

    live.engine.deliver_briefing = _watching
    try:
        await scheduler._job_weekday()
    finally:
        live.engine.deliver_briefing = real
    assert seen["claim"]["result"] == "started"
    assert len(seen["briefings"]) == 1 and seen["briefings"][0]["delivered_at"] == ""
    assert (await live.briefings())[0]["delivered_at"]


async def test_an_empty_briefing_is_not_sent_and_does_not_use_up_the_claim(live):
    live.cycle.sources = {"rss": []}
    await scheduler._job_weekday()
    assert live.sends() == 0
    assert await live.store.rows("bulletin_delivery_log", "id") == []
    assert len(live.alerts) == 1 and "FAILED" in live.alerts[0][0]
    body = live.alerts[0][1]
    assert "will retry" not in body, "the watchdog does not retry once a briefing is stored"
    assert "Do not count on an automatic retry" in body
    assert f"/api/v1/bulletin/run/{live.agency}?auto_deliver=true" in body
    # Articles arrive; the catch-up can still deliver today's bulletin, once.
    await live.restart(hydrate=False)
    live.engine._briefings.clear()
    async with __import__("app.core.database", fromlist=["x"]).async_session_maker() as s:
        await s.execute(text("DELETE FROM bulletin_briefings WHERE agency_id = :a"),
                        {"a": live.agency})
        await s.commit()
    await scheduler.ensure_todays_briefing(source="watchdog")
    assert live.sends() == 1


async def test_a_cycle_that_raises_releases_the_in_process_guard(live, monkeypatch):
    """A failed attempt used to leave the guard set, so the retry was answered
    'already_running' and counted as success with no alert."""
    calls = {"n": 0}
    real = live.engine._run_daily_cycle

    async def _fails_once(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("synthetic failure on the first attempt")
        return await real(*args, **kwargs)

    monkeypatch.setattr(live.engine, "_run_daily_cycle", _fails_once)
    await scheduler._job_weekday()
    assert calls["n"] == 2 and live.sends() == 1 and live.alerts == []
    assert live.engine._running_cycles == {}
async def test_scheduled_fire_with_the_store_unavailable_still_delivers_and_alerts(
        live, monkeypatch):
    """Fail open, by decision: the 00:01 ET fire must not be lost to a guard fault."""
    _database_down(live, monkeypatch)
    await scheduler._job_weekday()
    assert live.sends() == 1
    assert live.alerts and all("single-run:unguarded" in key for _s, _b, key in live.alerts)


async def test_catch_up_with_the_store_unavailable_does_not_deliver_and_alerts(
        live, monkeypatch):
    """Fail closed, by decision: catch-up cannot know what was already sent."""
    _database_down(live, monkeypatch)
    await scheduler.ensure_todays_briefing(source="startup")
    await scheduler.ensure_todays_briefing(source="watchdog")
    assert live.sends() == 0 and live.engine._briefings == {}
    # One per pass here; in service send_alert keeps it to one a day per reason.
    assert {key for _s, _b, key in live.alerts} == {f"single-run:catch-up:{live.agency}"}
    assert len(live.alerts) == 2


async def test_catch_up_does_not_deliver_when_the_lock_cannot_be_taken(live, monkeypatch):
    async def _broken(*_args, **_kwargs):
        raise ConnectionError("synthetic: database unreachable")

    monkeypatch.setattr(scheduler, "_try_lock", _broken)
    await scheduler.ensure_todays_briefing(source="watchdog")
    assert live.sends() == 0 and len(live.alerts) == 1


# ── Eastern-date boundaries, with the container clock on UTC ─────────────────
class _UtcContainerClock(datetime):
    """`datetime.now()` as a UTC container gives it; `now(tz)` stays correct."""

    instant = datetime(2026, 12, 9, 4, 30, tzinfo=UTC)

    @classmethod
    def now(cls, tz=None):
        return cls.instant.astimezone(tz) if tz else cls.instant.replace(tzinfo=None)


@pytest.fixture
def boundary(store, monkeypatch):
    """A stubbed cycle and a controllable clock: only the decision is under test."""
    engine = store.engine
    only = {store.agency_id: engine._agencies[store.agency_id]}
    engine._agencies.clear()
    engine._agencies.update(only)
    h = SimpleNamespace(store=store, engine=engine, agency=store.agency_id, runs=[], alerts=[])

    async def _cycle(**kwargs):
        h.runs.append(kwargs)
        return {"in_briefing": 3, "status": "delivered", "delivery": {"status": "delivered"}}

    async def _alert(subject, body, *, reason_key=""):
        h.alerts.append(reason_key)

    monkeypatch.setattr(engine, "run_daily_cycle", _cycle)
    monkeypatch.setattr(scheduler, "send_alert", _alert)
    monkeypatch.setattr(scheduler, "_alerted", set())
    monkeypatch.setattr(scheduler, "datetime", _UtcContainerClock)

    def _at(instant_utc):
        monkeypatch.setattr(_UtcContainerClock, "instant", instant_utc)

    async def _delivered_at(instant_utc):
        """A briefing generated and delivered at that instant, as the cycle stores it."""
        local = instant_utc.replace(tzinfo=None)           # the UTC container's clock
        bid = f"{h.agency}_{local.strftime('%Y%m%d_%H%M%S')}"
        b = make_briefing(engine, bid, [], agency_id=h.agency,
                          generated_at=instant_utc.isoformat())
        b.delivered_at = instant_utc.isoformat()
        engine._briefings[bid] = b
        await store.store.save_briefing(asdict(b))

    h.at, h.delivered_at = _at, _delivered_at
    return h


@pytest.mark.parametrize("delivered,checked", [
    # Tuesday 8 December: delivered 00:01 ET, watchdog at 23:30 ET (9 December in UTC).
    (datetime(2026, 12, 8, 5, 1, tzinfo=UTC), datetime(2026, 12, 9, 4, 30, tzinfo=UTC)),
    # Just after the UTC date rolls over, 19:30 ET.
    (datetime(2026, 12, 8, 5, 1, tzinfo=UTC), datetime(2026, 12, 9, 0, 30, tzinfo=UTC)),
    # Fall back, Saturday 31 October into the 25-hour Sunday is not a delivery day,
    # so use Tuesday 3 November (EST) and Tuesday 10 March (EDT).
    (datetime(2026, 11, 3, 5, 1, tzinfo=UTC), datetime(2026, 11, 4, 4, 30, tzinfo=UTC)),
    (datetime(2026, 3, 10, 4, 1, tzinfo=UTC), datetime(2026, 3, 11, 3, 30, tzinfo=UTC)),
    # The Monday after each change: 9 March (EDT) and 2 November (EST).
    (datetime(2026, 3, 9, 4, 1, tzinfo=UTC), datetime(2026, 3, 10, 3, 30, tzinfo=UTC)),
    (datetime(2026, 11, 2, 5, 1, tzinfo=UTC), datetime(2026, 11, 3, 4, 30, tzinfo=UTC)),
])
@pytest.mark.parametrize("memory", ["hydrated", "empty"])
async def test_late_evening_eastern_is_still_the_same_delivery_day(
        boundary, delivered, checked, memory):
    await boundary.delivered_at(delivered)
    if memory == "empty":
        boundary.engine._briefings.clear()
    boundary.at(checked)
    await scheduler.ensure_todays_briefing(source="watchdog")
    assert boundary.runs == [], "no second delivering cycle in the evening"
    assert boundary.alerts == []


@pytest.mark.parametrize("yesterday,checked,lookback", [
    # Wednesday 9 December 00:01 ET: Tuesday's bulletin does not count for today.
    (datetime(2026, 12, 8, 5, 1, tzinfo=UTC), datetime(2026, 12, 9, 5, 1, tzinfo=UTC), 24),
    # Monday 9 March 00:01 EDT, the day after the clocks went forward; Saturday's exists.
    (datetime(2026, 3, 7, 5, 1, tzinfo=UTC), datetime(2026, 3, 9, 4, 1, tzinfo=UTC), 72),
    # Monday 2 November 00:01 EST, the day after the clocks went back.
    (datetime(2026, 10, 31, 4, 1, tzinfo=UTC), datetime(2026, 11, 2, 5, 1, tzinfo=UTC), 72),
])
async def test_just_after_midnight_eastern_is_a_new_delivery_day(
        boundary, yesterday, checked, lookback):
    await boundary.delivered_at(yesterday)
    boundary.at(checked)
    await scheduler.ensure_todays_briefing(source="watchdog")
    assert len(boundary.runs) == 1
    assert boundary.runs[0]["auto_deliver"] is True
    assert boundary.runs[0]["lookback_hours"] == lookback
    assert boundary.runs[0]["scheduled_slot"] == scheduler.et_date(checked).isoformat()


async def test_before_the_run_time_and_on_sunday_nothing_is_due(boundary):
    boundary.at(datetime(2026, 12, 9, 5, 0, 30, tzinfo=UTC))      # 00:00:30 ET Wednesday
    await scheduler.ensure_todays_briefing(source="watchdog")
    boundary.at(datetime(2026, 12, 6, 17, 0, tzinfo=UTC))         # Sunday noon ET
    await scheduler.ensure_todays_briefing(source="watchdog")
    # Sunday 22:00 ET is Monday in UTC: still Sunday for the plan.
    boundary.at(datetime(2026, 12, 7, 3, 0, tzinfo=UTC))
    await scheduler.ensure_todays_briefing(source="watchdog")
    assert boundary.runs == []


async def test_a_briefing_generated_today_without_delivery_stops_the_catch_up(boundary):
    """Unchanged rule, new source: any briefing for today's ET date is 'done' for
    the catch-up, now read from the database as well as from memory."""
    instant = datetime(2026, 12, 8, 13, 0, tzinfo=UTC)            # 08:00 ET, operator run
    bid = f"{boundary.agency}_20261208_130000"
    b = make_briefing(boundary.engine, bid, [], agency_id=boundary.agency,
                      generated_at=instant.isoformat())
    await boundary.store.store.save_briefing(asdict(b))
    boundary.at(datetime(2026, 12, 8, 15, 0, tzinfo=UTC))
    await scheduler.ensure_todays_briefing(source="watchdog")
    assert boundary.runs == []


# ── B-1: a failed send does not claim a delivery time ────────────────────────
async def test_approve_does_not_stamp_a_delivery_time_when_the_send_failed(live):
    engine = live.engine
    bid = f"{live.agency}_20261204_000100"
    engine._briefings[bid] = make_briefing(engine, bid, [], agency_id=live.agency,
                                           status="pending_approval")
    live.mail_status = 500
    failed = await engine.approve_and_deliver(bid)
    assert failed["status"] == "error"
    assert engine._briefings[bid].delivered_at == ""
    stored = [b for b in await live.briefings() if b["briefing_id"] == bid][0]
    assert stored["delivered_at"] == "" and stored["status"] == "error"

    live.mail_status = 200
    sent = await engine.approve_and_deliver(bid)
    assert sent["status"] == "delivered" and engine._briefings[bid].delivered_at


# ── Independent review 2026-12-06: F1, F5, F6, F8 ────────────────────────────
class _Killed(BaseException):
    """The process stopping. Not an Exception, so nothing in the code handles it."""


def _today():
    return scheduler.et_date(datetime.now(UTC)).isoformat()


async def _next_process_catches_up(live, monkeypatch, *, hydrate=True, passes=1):
    monkeypatch.setattr(scheduler, "UNCONFIRMED_AFTER_S", 0)
    await live.restart(hydrate=hydrate)
    live.alerts.clear()
    for _ in range(passes):
        await scheduler.ensure_todays_briefing(source="watchdog")


def _assert_one_unconfirmed_alert(live, briefing_id, *, key=None):
    assert len(live.alerts) == 1, live.alerts
    subject, body, reason_key = live.alerts[0]
    assert "NOT CONFIRMED" in subject
    assert reason_key == (key or f"unconfirmed:{live.agency}")
    assert briefing_id in body
    assert f"/api/v1/bulletin/send/{live.agency}/{briefing_id}" in body
    assert "may or may not have gone out" in body
    assert "@" not in body, "no address in an alert"


@pytest.mark.parametrize("hydrate", [True, False], ids=["memory restored", "memory empty"])
async def test_killed_after_the_save_and_before_the_claim_alerts_and_does_not_send(
        live, monkeypatch, hydrate):
    real = live.engine._deliver_once

    async def _dies(*_args, **_kwargs):
        raise _Killed()

    monkeypatch.setattr(live.engine, "_deliver_once", _dies)
    with pytest.raises(_Killed):
        await scheduler.run_weekday_delivery(live.agency)
    monkeypatch.setattr(live.engine, "_deliver_once", real)
    stored = await live.briefings()
    assert len(stored) == 1 and stored[0]["delivered_at"] == ""
    assert await live.store.rows("bulletin_delivery_log", "id") == []
    assert live.sends() == 0

    await _next_process_catches_up(live, monkeypatch, hydrate=hydrate)
    assert live.sends() == 0, "never an automatic send for a briefing that already exists"
    assert len(await live.briefings()) == 1, "and no second briefing"
    _assert_one_unconfirmed_alert(live, stored[0]["briefing_id"])
    assert "no scheduled send is recorded" in live.alerts[0][1]


@pytest.mark.parametrize("hydrate", [True, False], ids=["memory restored", "memory empty"])
async def test_killed_after_the_claim_and_before_the_send_alerts_and_does_not_send(
        live, monkeypatch, hydrate):
    real = live.engine.deliver_briefing

    async def _dies(*_args, **_kwargs):
        raise _Killed()

    monkeypatch.setattr(live.engine, "deliver_briefing", _dies)
    with pytest.raises(_Killed):
        await scheduler.run_weekday_delivery(live.agency)
    monkeypatch.setattr(live.engine, "deliver_briefing", real)
    stored = await live.briefings()
    assert await live.store.rows("bulletin_delivery_log", "result") == [("started",)]
    assert live.sends() == 0

    await _next_process_catches_up(live, monkeypatch, hydrate=hydrate, passes=2)
    assert live.sends() == 0 and len(await live.briefings()) == 1
    assert await live.store.rows("bulletin_delivery_log", "result") == [("started",)], \
        "the claim row is not rewritten by the check"
    # Two passes raised it twice here because send_alert is stubbed; both carry
    # the one reason key that send_alert collapses to one e-mail a day.
    assert {a[2] for a in live.alerts} == {f"unconfirmed:{live.agency}"}
    live.alerts[:] = live.alerts[:1]
    _assert_one_unconfirmed_alert(live, stored[0]["briefing_id"])
    assert "STARTED and never confirmed" in live.alerts[0][1]


async def test_the_unconfirmed_alert_is_sent_once_a_day_by_the_real_alert_function(
        live, monkeypatch):
    """With the real send_alert: two hourly passes, one alert e-mail."""
    async def _dies(*_args, **_kwargs):
        raise _Killed()

    real_deliver = live.engine.deliver_briefing
    monkeypatch.setattr(live.engine, "deliver_briefing", _dies)
    with pytest.raises(_Killed):
        await scheduler.run_weekday_delivery(live.agency)
    monkeypatch.setattr(live.engine, "deliver_briefing", real_deliver)

    monkeypatch.setattr(scheduler, "UNCONFIRMED_AFTER_S", 0)
    monkeypatch.setenv("SENDGRID_API_KEY", "synthetic-key")
    monkeypatch.setattr(scheduler, "send_alert", _REAL_SEND_ALERT)
    await live.restart(hydrate=True)
    before = live.sends()
    await scheduler.ensure_todays_briefing(source="watchdog")
    await scheduler.ensure_todays_briefing(source="watchdog")
    assert live.sends() - before == 1, "one alert e-mail, to the alert address only"
    sent = json.loads(live.http.requests[-1].content)
    assert [t["email"] for t in sent["personalizations"][0]["to"]] == [scheduler.ALERT_EMAIL]
    assert "NOT CONFIRMED" in sent["subject"]


async def test_a_delivery_still_in_progress_is_not_reported(live, monkeypatch):
    async def _dies(*_args, **_kwargs):
        raise _Killed()

    real = live.engine.deliver_briefing
    monkeypatch.setattr(live.engine, "deliver_briefing", _dies)
    with pytest.raises(_Killed):
        await scheduler.run_weekday_delivery(live.agency)
    monkeypatch.setattr(live.engine, "deliver_briefing", real)
    await live.restart(hydrate=True)
    live.alerts.clear()
    assert scheduler.UNCONFIRMED_AFTER_S == 300
    await scheduler.ensure_todays_briefing(source="startup")
    assert live.alerts == [] and live.sends() == 0, "a claim seconds old may still be sending"


@pytest.mark.parametrize("hydrate", [True, False], ids=["memory restored", "memory empty"])
async def test_a_confirmed_delivery_raises_no_alert(live, monkeypatch, hydrate):
    await scheduler._job_weekday()
    assert live.sends() == 1
    await _next_process_catches_up(live, monkeypatch, hydrate=hydrate, passes=2)
    assert live.alerts == [] and live.sends() == 1


async def test_a_failed_send_is_reported_again_by_a_new_process_under_the_same_key(
        live, monkeypatch):
    live.mail_status = 500
    await scheduler._job_weekday()
    first_key = live.alerts[0][2]
    stored = await live.briefings()
    live.mail_status = 200
    await _next_process_catches_up(live, monkeypatch)
    assert live.sends() == 1, "the failed attempt; nothing since"
    _assert_one_unconfirmed_alert(live, stored[0]["briefing_id"], key=first_key)
    assert "recorded as FAILED" in live.alerts[0][1]


async def test_no_alert_once_an_operator_has_sent_the_unconfirmed_briefing(live, monkeypatch):
    async def _dies(*_args, **_kwargs):
        raise _Killed()

    real = live.engine.deliver_briefing
    monkeypatch.setattr(live.engine, "deliver_briefing", _dies)
    with pytest.raises(_Killed):
        await scheduler.run_weekday_delivery(live.agency)
    monkeypatch.setattr(live.engine, "deliver_briefing", real)
    await live.restart(hydrate=True)
    briefing_id = (await live.briefings())[0]["briefing_id"]
    sent = await live.engine.send_briefing_email(briefing_id)
    assert sent["status"] == "delivered" and live.sends() == 1
    await _next_process_catches_up(live, monkeypatch, passes=2)
    assert live.alerts == [] and live.sends() == 1


async def test_the_unconfirmed_check_never_raises_when_the_database_is_down(
        live, monkeypatch):
    await scheduler._job_weekday()
    _database_down(live, monkeypatch)
    live.alerts.clear()
    await scheduler._alert_if_delivery_unconfirmed(live.agency, scheduler.et_date(datetime.now(UTC)))
    assert live.alerts == []


# F5 ── cancellation around the lock ──────────────────────────────────────────
class _HangingConnection:
    """A real connection whose next statement never returns."""

    def __init__(self, real):
        self.real = real
        self.reached = asyncio.Event()
        self.discarded = False

    async def invalidate(self, *args, **kwargs):
        self.discarded = True
        await self.real.invalidate(*args, **kwargs)

    async def execute(self, *_args, **_kwargs):
        self.reached.set()
        await asyncio.Event().wait()

    def __getattr__(self, name):
        return getattr(self.real, name)


async def _lock_is_free(live, key):
    conn = await live.store.store.acquire_run_lock(key)
    await live.store.store.release_run_lock(conn, key)
    return conn is not None


async def test_a_release_cancelled_midway_discards_the_connection_and_re_raises(live):
    key = scheduler.single_run_key("delivery", live.agency, scheduler.et_date(datetime.now(UTC)))
    real = await live.store.store.acquire_run_lock(key)
    hanging = _HangingConnection(real)
    task = asyncio.ensure_future(live.store.store.release_run_lock(hanging, key))
    await asyncio.wait_for(hanging.reached.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    assert hanging.discarded, "a connection that may still hold the lock is not pooled"
    assert await _lock_is_free(live, key)


async def test_an_acquire_cancelled_midway_discards_the_connection_and_re_raises(
        live, monkeypatch):
    from app.core import database

    key = scheduler.single_run_key("delivery", live.agency, scheduler.et_date(datetime.now(UTC)))
    real_engine = database.engine
    made = []

    class _Engine:
        async def connect(self):
            made.append(_HangingConnection(await real_engine.connect()))
            return made[-1]

    monkeypatch.setattr(database, "engine", _Engine())
    task = asyncio.ensure_future(live.store.store.acquire_run_lock(key))
    for _ in range(1000):                       # bounded: fail, never hang
        if made:
            break
        await asyncio.sleep(0.01)
    assert made, "acquire_run_lock never asked for a connection"
    await asyncio.wait_for(made[0].reached.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    assert made[0].discarded
    monkeypatch.setattr(database, "engine", real_engine)
    assert await _lock_is_free(live, key)


async def test_a_scheduled_run_cancelled_midway_releases_the_lock(live, monkeypatch):
    key = scheduler.single_run_key("delivery", live.agency, scheduler.et_date(datetime.now(UTC)))
    started = asyncio.Event()

    async def _hangs(**_kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(live.engine, "run_daily_cycle", _hangs)
    task = asyncio.ensure_future(scheduler._job_weekday())
    await started.wait()
    assert not await _lock_is_free(live, key)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await _lock_is_free(live, key)
    assert live.sends() == 0 and live.alerts == []


# F6 ── the preview sends nothing, and its alert says so ──────────────────────
async def test_a_preview_without_its_lock_runs_and_its_alert_promises_no_second_copy(
        live, monkeypatch):
    async def _broken(*_args, **_kwargs):
        raise ConnectionError("synthetic: database unreachable")

    monkeypatch.setattr(scheduler, "_try_lock", _broken)
    await scheduler._job_preview()
    assert live.sends() == 0 and len(await live.briefings()) == 1
    assert len(live.alerts) == 1
    subject, body, key = live.alerts[0]
    assert key == f"single-run:unguarded-preview:{live.agency}" and "preview" in subject
    assert "sends no e-mail" in body and "second copy" not in body


async def test_a_delivery_without_its_lock_still_warns_of_a_possible_second_copy(
        live, monkeypatch):
    async def _broken(*_args, **_kwargs):
        raise ConnectionError("synthetic: database unreachable")

    monkeypatch.setattr(scheduler, "_try_lock", _broken)
    await scheduler._job_weekday()
    assert live.sends() == 1
    assert any("second copy may have been sent" in body for _s, body, _k in live.alerts)


# F8 ── the claim table missing, or refusing writes, in a real database ───────
class _ClaimTable:
    """Break bulletin_delivery_log in the disposable database, and always put it
    back. `missing`: the table is renamed away. `read_only`: a trigger refuses
    every INSERT and UPDATE, as a role without those grants would be refused."""

    def __init__(self, mode):
        self.mode = mode

    async def _run(self, *statements):
        from app.core.database import async_session_maker

        async with async_session_maker() as s:
            for statement in statements:
                await s.execute(text(statement))
            await s.commit()

    async def __aenter__(self):
        if self.mode == "missing":
            await self._run("ALTER TABLE bulletin_delivery_log "
                            "RENAME TO bulletin_delivery_log_a21_away")
        else:
            await self._run(
                "CREATE OR REPLACE FUNCTION a21_refuse_write() RETURNS trigger AS $$ "
                "BEGIN RAISE EXCEPTION 'permission denied for table bulletin_delivery_log' "
                "USING ERRCODE = '42501'; END $$ LANGUAGE plpgsql",
                "CREATE TRIGGER a21_refuse_write BEFORE INSERT OR UPDATE "
                "ON bulletin_delivery_log FOR EACH ROW EXECUTE FUNCTION a21_refuse_write()")
        return self

    async def __aexit__(self, *_exc):
        if self.mode == "missing":
            await self._run("ALTER TABLE bulletin_delivery_log_a21_away "
                            "RENAME TO bulletin_delivery_log")
        else:
            await self._run("DROP TRIGGER IF EXISTS a21_refuse_write ON bulletin_delivery_log",
                            "DROP FUNCTION IF EXISTS a21_refuse_write()")


@pytest.mark.parametrize("mode", ["missing", "read_only"])
async def test_scheduled_fire_with_the_claim_table_unusable_sends_once_and_alerts(live, mode):
    async with _ClaimTable(mode):
        await scheduler._job_weekday()                      # must not raise
        assert live.sends() == 1, "fails open: the morning bulletin still goes"
        assert live.alerts, "and a person is told the guard was not there"
        assert {key for _s, _b, key in live.alerts} == {f"single-run:unguarded:{live.agency}"}
        stored = await live.briefings()
        assert len(stored) == 1 and stored[0]["delivered_at"]
    assert await live.store.rows("bulletin_delivery_log", "id") == []


@pytest.mark.parametrize("mode", ["missing", "read_only"])
async def test_catch_up_with_the_claim_table_unusable_sends_nothing_and_alerts(live, mode):
    async with _ClaimTable(mode):
        await scheduler.ensure_todays_briefing(source="startup")    # must not raise
        await scheduler.ensure_todays_briefing(source="watchdog")
        assert live.sends() == 0, "fails closed: it cannot know whether one was sent"
        assert live.alerts
        assert {key for _s, _b, key in live.alerts} == {f"single-run:catch-up:{live.agency}"}
        if mode == "missing":
            assert await live.briefings() == [], "held before generating anything"
    assert await live.store.rows("bulletin_delivery_log", "id") == []


@pytest.mark.parametrize("mode", ["missing", "read_only"])
async def test_the_claim_functions_report_an_unusable_table_as_store_unavailable(store, mode):
    async with _ClaimTable(mode):
        with pytest.raises(store.store.StoreUnavailable):
            await store.store.claim_scheduled_delivery(store.agency_id, "2026-12-08", "b")
        assert await store.store.finish_scheduled_delivery(
            store.agency_id, "2026-12-08", "b", "delivered") is False
        if mode == "missing":
            with pytest.raises(store.store.StoreUnavailable):
                await store.store.scheduled_delivery_claim(store.agency_id, "2026-12-08")
    assert await store.store.claim_scheduled_delivery(store.agency_id, "2026-12-08", "b") is True

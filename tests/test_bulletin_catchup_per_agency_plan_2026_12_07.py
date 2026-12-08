"""The catch-up judges every agency on the Eastern date at which it reaches it.

Review finding (PR #285, CodeRabbit, `scheduler.py` 609-611): the catch-up read
the clock and chose the plan (label, lookback, Sunday / too-early exits) once,
before looping over agencies. If an earlier agency's cycle ran past midnight
Eastern, the next agency ran with the new day's date (and so claimed the new
day's delivery slot) but the previous day's plan, before 00:01 ET, and the
real 00:01 run for the new day then found the slot taken.

No database, no e-mail and no scheduler: the engine module is replaced by a
stand-in with two synthetic agencies and no briefings, the clock is a fake,
and `_run_scheduled` is replaced by a recorder that advances the clock the way
a long cycle would.
"""
from __future__ import annotations

import sys
import types
from datetime import date, datetime, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.bulletin_intelligence import scheduler

pytestmark = pytest.mark.regression

ET = ZoneInfo("America/New_York")


class _Clock(datetime):
    instant = datetime(2026, 12, 7, 23, 30, tzinfo=ET)  # Monday 23:30 ET

    @classmethod
    def now(cls, tz=None):
        return cls.instant.astimezone(tz) if tz else cls.instant.astimezone(timezone.utc).replace(tzinfo=None)


@pytest.fixture
def harness(monkeypatch):
    agencies = [SimpleNamespace(agency_id="synthetic_a"), SimpleNamespace(agency_id="synthetic_b")]
    fake_engine = types.ModuleType("app.bulletin_intelligence.engine")
    fake_engine.list_agencies = lambda: list(agencies)
    fake_engine._briefings = {}
    monkeypatch.setitem(sys.modules, "app.bulletin_intelligence.engine", fake_engine)
    monkeypatch.setattr(scheduler, "datetime", _Clock)
    monkeypatch.setattr(_Clock, "instant", datetime(2026, 12, 7, 23, 30, tzinfo=ET))

    h = SimpleNamespace(runs=[], advance_to={})

    async def _record(agency_id, *, label, auto_deliver, lookback_hours, catch_up=False, day=None):
        h.runs.append({"agency": agency_id, "label": label, "lookback": lookback_hours,
                       "day": day, "auto_deliver": auto_deliver, "catch_up": catch_up})
        if agency_id in h.advance_to:  # this agency's cycle ran this long
            monkeypatch.setattr(_Clock, "instant", h.advance_to[agency_id])
        return {"agency_id": agency_id, "status": "delivered"}

    async def _no_alert(*_a, **_k):
        raise AssertionError("no alert expected in this test")

    monkeypatch.setattr(scheduler, "_run_scheduled", _record)
    monkeypatch.setattr(scheduler, "_alert_if_delivery_unconfirmed", _no_alert)
    return h


async def test_an_agency_reached_after_midnight_but_before_0001_is_not_run(harness):
    # Agency A's Monday catch-up runs until Tuesday 00:00:30 ET.
    harness.advance_to["synthetic_a"] = datetime(2026, 12, 8, 0, 0, 30, tzinfo=ET)
    await scheduler.ensure_todays_briefing(source="watchdog")
    assert [r["agency"] for r in harness.runs] == ["synthetic_a"]
    assert harness.runs[0]["day"] == date(2026, 12, 7)
    assert harness.runs[0]["lookback"] == 72  # Monday rollup


async def test_an_agency_reached_after_0001_uses_the_new_days_plan_and_date(harness):
    harness.advance_to["synthetic_a"] = datetime(2026, 12, 8, 0, 5, tzinfo=ET)
    await scheduler.ensure_todays_briefing(source="watchdog")
    assert [r["agency"] for r in harness.runs] == ["synthetic_a", "synthetic_b"]
    a, b = harness.runs
    assert (a["day"], a["lookback"]) == (date(2026, 12, 7), 72)
    assert (b["day"], b["lookback"], b["label"]) == (date(2026, 12, 8), 24, "weekday catch-up")


async def test_an_agency_reached_on_sunday_is_not_run(harness, monkeypatch):
    monkeypatch.setattr(_Clock, "instant", datetime(2026, 12, 12, 23, 30, tzinfo=ET))  # Saturday
    harness.advance_to["synthetic_a"] = datetime(2026, 12, 13, 0, 30, tzinfo=ET)    # Sunday
    await scheduler.ensure_todays_briefing(source="watchdog")
    assert [r["agency"] for r in harness.runs] == ["synthetic_a"]
    assert harness.runs[0]["day"] == date(2026, 12, 12)


async def test_same_day_agencies_share_the_plan_and_date(harness):
    await scheduler.ensure_todays_briefing(source="watchdog")
    assert [(r["agency"], r["day"], r["lookback"]) for r in harness.runs] == [
        ("synthetic_a", date(2026, 12, 7), 72), ("synthetic_b", date(2026, 12, 7), 72)]
    assert all(r["auto_deliver"] and r["catch_up"] for r in harness.runs)

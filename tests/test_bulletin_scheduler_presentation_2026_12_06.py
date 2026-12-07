"""FCC Bulletin: scheduler presentation, retry and self-heal.

Two things are covered.

1. The scheduler block that GET /api/v1/bulletin/health returns. The frontend
   Ops Console reads `health.scheduler.running` and `health.scheduler.run_time_et`
   from that route (frontend src/app/bulletin/components/OpsConsole.js; the M-2
   fix in frontend PR #125 moved the card to this route from the app-root
   /health, which carries no scheduler state). The names and types are pinned
   here so the two sides cannot drift.

2. Retry, backoff, alert de-duplication and the catch-up watchdog.

No real cycle runs, nothing is sent, and no timer waits: `run_daily_cycle`,
`asyncio.sleep` and `send_alert` are replaced. One test starts the real
APScheduler inside the test's own event loop with the start-up catch-up
replaced, reads its job table and shuts it down; no job fires.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest

from app.bulletin_intelligence import scheduler
from bulletin_regression_support_2026_12_06 import (  # noqa: F401  (fixtures)
    bulletin_state, make_article, make_briefing)

B = "/api/v1/bulletin"
pytestmark = pytest.mark.usefixtures("no_outbound_network")


@pytest.fixture
def stopped(monkeypatch):
    monkeypatch.setattr(scheduler, "_scheduler", None)
    monkeypatch.setattr(scheduler, "_alerted", set())
    return scheduler


class _FakeScheduler:
    running = True

    def __init__(self, jobs):
        self._jobs = jobs

    def get_jobs(self):
        return self._jobs


# ── Presentation ─────────────────────────────────────────────────────────────
def test_status_when_the_scheduler_is_not_running(stopped):
    status = scheduler.scheduler_status()
    assert status == {
        "running": False, "run_hour_et": 0, "run_minute_et": 1, "run_time_et": "00:01",
        "alert_email": scheduler.ALERT_EMAIL, "jobs": [],
    }
    assert status["running"] is False, "a boolean, not a falsy None"


def test_status_lists_jobs_with_their_next_run_when_running(stopped, monkeypatch):
    due = datetime(2026, 12, 7, 0, 1, tzinfo=scheduler.ET)
    monkeypatch.setattr(scheduler, "_scheduler", _FakeScheduler([
        SimpleNamespace(id="weekday_delivery", name="Tue-Sat", next_run_time=due),
        SimpleNamespace(id="paused", name="Paused job", next_run_time=None),
    ]))
    status = scheduler.scheduler_status()
    assert status["running"] is True
    assert status["jobs"] == [
        {"id": "weekday_delivery", "name": "Tue-Sat", "next_run": due.isoformat()},
        {"id": "paused", "name": "Paused job", "next_run": None},
    ]


def test_a_scheduler_object_that_has_stopped_reads_as_not_running(stopped, monkeypatch):
    fake = _FakeScheduler([SimpleNamespace(id="x", name="x", next_run_time=None)])
    fake.running = False
    monkeypatch.setattr(scheduler, "_scheduler", fake)
    assert scheduler.scheduler_status()["running"] is False
    assert scheduler.scheduler_status()["jobs"] == []


def test_health_route_carries_the_block_the_ops_console_reads(client, stopped, bulletin_state):
    r = client.get(f"{B}/health")
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"module", "status", "version", "agencies_registered",
                         "articles_in_memory", "briefings_in_memory", "persisted",
                         "scheduler"}
    assert (body["module"], body["status"]) == ("bulletin_intelligence", "active")
    sched = body["scheduler"]
    # The two fields the Scheduler card renders.
    assert sched["running"] is False
    assert sched["run_time_et"] == "00:01"
    assert isinstance(sched["jobs"], list)
    assert body["articles_in_memory"] == 0 and body["briefings_in_memory"] == 0
    assert body["agencies_registered"] >= 2


def test_health_route_reports_running_true_with_jobs(client, stopped, monkeypatch):
    monkeypatch.setattr(scheduler, "_scheduler", _FakeScheduler([
        SimpleNamespace(id="bulletin_watchdog", name="Hourly watchdog", next_run_time=None)]))
    sched = client.get(f"{B}/health").json()["scheduler"]
    assert sched["running"] is True and sched["run_time_et"] == "00:01"
    assert [j["id"] for j in sched["jobs"]] == ["bulletin_watchdog"]


def test_health_route_still_answers_when_the_status_function_fails(client, monkeypatch):
    def _boom():
        raise RuntimeError("synthetic failure")

    monkeypatch.setattr(scheduler, "scheduler_status", _boom)
    r = client.get(f"{B}/health")
    assert r.status_code == 200
    assert r.json()["scheduler"] == {"running": False}, \
        "the card then shows 'Off' with no time: run_time_et is absent on this path"


def test_health_route_exposes_the_operator_alert_address_without_a_credential(client, stopped):
    """Pins current behaviour. OBSERVATION B-7 (2026-12-06): /health is a public
    route and its scheduler block includes `alert_email`, the operator mailbox
    that failure alerts go to. Nothing in the frontend reads that field."""
    assert client.get(f"{B}/health").json()["scheduler"]["alert_email"] == scheduler.ALERT_EMAIL


async def test_the_real_scheduler_registers_the_four_jobs(stopped, monkeypatch):
    pytest.importorskip("apscheduler")

    async def _no_catchup():
        return None

    monkeypatch.setattr(scheduler, "_startup_catchup", _no_catchup)
    scheduler.start_scheduler()
    try:
        status = scheduler.scheduler_status()
        assert status["running"] is True
        assert {j["id"] for j in status["jobs"]} == {
            "sunday_preview", "monday_delivery", "weekday_delivery", "bulletin_watchdog"}
        for job in status["jobs"]:
            assert job["next_run"] and datetime.fromisoformat(job["next_run"]).tzinfo
            assert job["name"]
        by_id = {j["id"]: datetime.fromisoformat(j["next_run"]) for j in status["jobs"]}
        assert (by_id["weekday_delivery"].hour, by_id["weekday_delivery"].minute) == (0, 1)
        assert by_id["weekday_delivery"].weekday() in (1, 2, 3, 4, 5)
        assert (by_id["monday_delivery"].weekday(), by_id["monday_delivery"].hour) == (0, 0)
        assert (by_id["sunday_preview"].weekday(), by_id["sunday_preview"].hour) == (6, 20)
        await asyncio.sleep(0)
    finally:
        scheduler._scheduler.shutdown(wait=False)
    await asyncio.sleep(0)
    assert scheduler.scheduler_status()["running"] is False


# ── Retry, backoff and alerting ──────────────────────────────────────────────
@pytest.fixture
def harness(stopped, bulletin_state, monkeypatch):
    """Replace the cycle, the backoff sleep and the alert sender."""
    import app.bulletin_intelligence.engine as engine

    h = SimpleNamespace(results=[], calls=[], sleeps=[], alerts=[], engine=engine)

    async def _cycle(**kwargs):
        h.calls.append(kwargs)
        outcome = h.results.pop(0) if h.results else {"in_briefing": 3, "status": "delivered"}
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    async def _sleep(seconds):
        h.sleeps.append(seconds)

    async def _alert(subject, body, *, reason_key=""):
        h.alerts.append((subject, body, reason_key))

    # The cross-process guard (advisory lock, delivery claim) needs a database
    # and is tested in test_bulletin_scheduler_single_run_2026_12_06.py. Here it
    # is replaced by one that always lets the run through, so these tests keep
    # to retry, backoff, alerting and the catch-up decision.
    async def _lock(_key):
        h.locks.append(_key)
        return object()

    async def _unlock(_conn, _key):
        h.unlocks.append(_key)

    async def _not_done(agency_id, day, *, include_briefings):
        return False

    h.locks, h.unlocks = [], []
    monkeypatch.setattr(scheduler, "_try_lock", _lock)
    monkeypatch.setattr(scheduler, "_unlock", _unlock)
    monkeypatch.setattr(scheduler, "_scheduled_delivery_done", _not_done)
    monkeypatch.setattr(engine, "run_daily_cycle", _cycle)
    monkeypatch.setattr(scheduler.asyncio, "sleep", _sleep)
    monkeypatch.setattr(scheduler, "send_alert", _alert)
    return h


def _run(**overrides):
    kwargs = dict(label="weekday delivery", auto_deliver=True, lookback_hours=24)
    kwargs.update(overrides)
    return scheduler._run_cycle_with_retry("fcc", **kwargs)


async def test_a_good_first_attempt_runs_once(harness):
    result = await _run()
    assert result == {"in_briefing": 3, "status": "delivered"}
    assert harness.calls == [{"agency_id": "fcc", "auto_deliver": True, "lookback_hours": 24}]
    assert harness.sleeps == [] and harness.alerts == []


async def test_a_failed_attempt_is_retried_after_the_backoff(harness):
    harness.results = [RuntimeError("feed provider down"), {"error": "store unavailable"},
                       {"in_briefing": 2, "status": "delivered"}]
    result = await _run()
    assert result["in_briefing"] == 2
    assert len(harness.calls) == 3
    assert harness.sleeps == [90, 90]
    assert harness.alerts == []


@pytest.mark.parametrize("outcome,expected", [
    (RuntimeError("boom"), "RuntimeError: boom"),
    ({"error": "store unavailable"}, "store unavailable"),
    ({"in_briefing": 0, "status": "delivered"}, "briefing produced 0 articles"),
])
async def test_three_failures_alert_once_and_report_the_last_error(harness, outcome, expected):
    harness.results = [outcome, outcome, outcome]
    result = await _run()
    assert expected in result["error"]
    assert len(harness.calls) == scheduler.MAX_CYCLE_ATTEMPTS == 3
    assert harness.sleeps == [90, 90], "no backoff after the final attempt"
    assert len(harness.alerts) == 1
    subject, body, key = harness.alerts[0]
    assert "FAILED" in subject and "weekday delivery" in subject
    assert expected in body and "NOT delivered" in body
    assert key == "weekday delivery:fcc"


async def test_a_failed_send_alerts_once_and_is_not_regenerated(harness):
    """The briefing exists; only the e-mail failed. One alert naming the manual
    send route, no second cycle."""
    harness.results = [{"in_briefing": 4, "status": "delivered", "briefing_id": "fcc_x",
                        "delivery": {"status": "error", "error": "smtp refused"}}]
    result = await _run()
    assert result["briefing_id"] == "fcc_x"
    assert len(harness.calls) == 1 and harness.sleeps == []
    assert len(harness.alerts) == 1
    subject, body, key = harness.alerts[0]
    assert "NOT e-mailed" in subject and key == "send-failed:fcc"
    assert "/api/v1/bulletin/send/fcc/fcc_x" in body and "smtp refused" in body
    assert "@" not in body, "no address in an alert body"


async def test_a_delivery_error_is_not_a_failure_for_a_preview_run(harness):
    harness.results = [{"in_briefing": 4, "status": "error"}]
    result = await _run(label="Sunday preview (no send)", auto_deliver=False, lookback_hours=48)
    assert result["in_briefing"] == 4 and len(harness.calls) == 1 and harness.alerts == []


async def test_a_cycle_already_running_elsewhere_is_left_alone(harness):
    harness.results = [{"status": "already_running", "delivering": True}]
    assert (await _run()) == {"status": "already_running", "delivering": True}
    assert len(harness.calls) == 1 and harness.sleeps == [] and harness.alerts == []


async def test_an_unregistered_agency_is_skipped_without_a_cycle(harness):
    result = await scheduler._run_cycle_with_retry(
        "not-an-agency", label="weekday delivery", auto_deliver=True, lookback_hours=24)
    assert "not registered" in result["error"]
    assert harness.calls == [] and harness.alerts == []


async def test_the_three_entry_points_use_the_agreed_windows(harness):
    await scheduler.run_weekday_delivery("fcc")
    await scheduler.run_monday_delivery("fcc")
    await scheduler.run_weekend_collection("fcc")
    assert [(c["auto_deliver"], c["lookback_hours"]) for c in harness.calls] == [
        (True, 24), (True, 72), (False, 48)]
    # A delivering run carries today's Eastern date as its slot and, being the
    # scheduled fire, sends even if the claim cannot be asked for. The preview
    # sends nothing, so it carries neither.
    today = scheduler.et_date(scheduler.datetime.now(scheduler.ET)).isoformat()
    assert [c.get("scheduled_slot") for c in harness.calls] == [today, today, None]
    assert [c.get("send_if_claim_unavailable") for c in harness.calls] == [True, True, None]
    assert harness.locks == harness.unlocks and len(harness.locks) == 3
    assert len(set(harness.locks)) == 2, "weekday and Monday share the delivery lock"


async def test_one_agency_failing_does_not_stop_the_others(harness, monkeypatch):
    seen = []

    async def _weekday(agency_id):
        seen.append(agency_id)
        if agency_id == "fcc":
            raise RuntimeError("synthetic failure for one agency")

    monkeypatch.setattr(scheduler, "run_weekday_delivery", _weekday)
    await scheduler.trigger_all_agencies("weekday")
    assert "fcc" in seen and "synth_other" in seen


async def test_an_unknown_mode_runs_nothing(harness):
    await scheduler.trigger_all_agencies("not-a-mode")
    assert harness.calls == []


async def test_alerts_are_sent_once_per_day_per_reason(stopped, monkeypatch):
    from bulletin_regression_support_2026_12_06 import install_mock_transport
    import httpx

    posts = []

    def _handler(request):
        posts.append(request)
        return httpx.Response(202)

    install_mock_transport(monkeypatch, _handler)
    monkeypatch.setenv("SENDGRID_API_KEY", "synthetic-key")
    await scheduler.send_alert("subject", "body", reason_key="weekday delivery:fcc")
    await scheduler.send_alert("subject", "body", reason_key="weekday delivery:fcc")
    await scheduler.send_alert("subject", "body", reason_key="weekday delivery:other")
    assert len(posts) == 2
    assert all(str(p.url) == "https://api.sendgrid.com/v3/mail/send" for p in posts)


async def test_an_alert_without_a_mail_key_is_logged_and_sends_nothing(stopped, monkeypatch):
    from bulletin_regression_support_2026_12_06 import install_mock_transport
    import httpx

    posts = []
    install_mock_transport(monkeypatch, lambda request: posts.append(request) or httpx.Response(202))
    monkeypatch.delenv("SENDGRID_API_KEY", raising=False)
    await scheduler.send_alert("subject", "body", reason_key="k")
    assert posts == []


async def test_a_failed_alert_send_does_not_raise(stopped, monkeypatch):
    from bulletin_regression_support_2026_12_06 import install_mock_transport
    import httpx

    install_mock_transport(monkeypatch, lambda request: httpx.Response(500))
    monkeypatch.setenv("SENDGRID_API_KEY", "synthetic-key")
    await scheduler.send_alert("subject", "body", reason_key="k2")


# ── Catch-up watchdog ────────────────────────────────────────────────────────
@pytest.mark.parametrize("day,expected", [
    (datetime(2026, 12, 6, 9, 0), None),                                    # Sunday
    (datetime(2026, 12, 7, 9, 0), ("weekday catch-up (Monday rollup)", 72)),
    (datetime(2026, 12, 8, 9, 0), ("weekday catch-up", 24)),
    (datetime(2026, 12, 12, 9, 0), ("weekday catch-up", 24)),               # Saturday
])
def test_what_should_have_been_delivered_today(day, expected):
    assert scheduler._todays_delivery_plan(day) == expected


TODAY_0001_ET = "2026-12-08T05:01:00+00:00"       # 00:01 ET on the fake clock's day


class _Clock(datetime):
    fixed = datetime(2026, 12, 8, 9, 30)

    @classmethod
    def now(cls, tz=None):
        return cls.fixed.replace(tzinfo=tz) if tz else cls.fixed


@pytest.fixture
def clock(monkeypatch):
    monkeypatch.setattr(scheduler, "datetime", _Clock)
    monkeypatch.setattr(_Clock, "fixed", datetime(2026, 12, 8, 9, 30))
    return _Clock


async def test_watchdog_runs_a_missed_delivery_for_each_agency_without_one(harness, clock):
    await scheduler.ensure_todays_briefing(source="watchdog")
    assert sorted(c["agency_id"] for c in harness.calls) == sorted(
        a.agency_id for a in harness.engine.list_agencies())
    assert {(c["auto_deliver"], c["lookback_hours"]) for c in harness.calls} == {(True, 24)}


async def test_watchdog_does_nothing_once_todays_briefing_exists(harness, clock):
    engine = harness.engine
    for agency in engine.list_agencies():
        bid = f"{agency.agency_id}_20261208_000100"
        engine._briefings[bid] = make_briefing(engine, bid, [], agency_id=agency.agency_id,
                                               generated_at=TODAY_0001_ET)
    await scheduler.ensure_todays_briefing(source="watchdog")
    await scheduler.ensure_todays_briefing(source="watchdog")
    assert harness.calls == []


async def test_watchdog_heals_only_the_agency_that_is_missing(harness, clock):
    engine = harness.engine
    for agency in engine.list_agencies():
        if agency.agency_id != "synth_other":
            bid = f"{agency.agency_id}_20261208_000100"
            engine._briefings[bid] = make_briefing(engine, bid, [], agency_id=agency.agency_id,
                                                   generated_at=TODAY_0001_ET)
    await scheduler.ensure_todays_briefing(source="watchdog")
    assert [c["agency_id"] for c in harness.calls] == ["synth_other"]
    assert harness.calls[0]["send_if_claim_unavailable"] is False, "catch-up holds the e-mail"


async def test_watchdog_uses_the_weekend_rollup_window_on_monday(harness, clock, monkeypatch):
    monkeypatch.setattr(clock, "fixed", datetime(2026, 12, 7, 6, 0))
    await scheduler.ensure_todays_briefing(source="startup")
    assert harness.calls and {c["lookback_hours"] for c in harness.calls} == {72}


@pytest.mark.parametrize("moment", [
    datetime(2026, 12, 6, 9, 0),      # Sunday: preview only
    datetime(2026, 12, 8, 0, 0),      # before 00:01: the scheduled job is not yet due
])
async def test_watchdog_does_not_run_when_nothing_is_due(harness, clock, monkeypatch, moment):
    monkeypatch.setattr(clock, "fixed", moment)
    await scheduler.ensure_todays_briefing(source="watchdog")
    assert harness.calls == []


async def test_watchdog_tick_never_raises(stopped, monkeypatch):
    async def _boom(**_kwargs):
        raise RuntimeError("synthetic failure")

    monkeypatch.setattr(scheduler, "ensure_todays_briefing", _boom)
    await scheduler._watchdog_tick()

"""QA workbook access fails closed; "today" is the Eastern date.

1. GET /briefings/{id}/excel-qa carries internal QA columns. It used to be
   guarded only when BULLETIN_AUTH_ENABLED=true, so an environment that lost the
   setting would serve it anonymously. It now requires a signed-in viewer
   whatever the flag says. The route module is loaded with the flag ON and with
   it OFF, and each copy's real dependencies are mounted in front of a stub
   handler (the export itself is not run): anonymous, expired, revoked, unknown
   role, disabled account, viewer and admin are checked for both.

2. GET /today/{agency} starts a collection when `get_today_briefing` finds
   nothing. That lookup compared the briefing-id prefix with the container's
   local date; on a UTC container that is "tomorrow" from 19:00/20:00 ET, so an
   evening call found nothing and started another cycle. It now uses the Eastern
   date of `generated_at`. Checked across the evening boundary and both DST days.

No database (the user row is a stand-in), no e-mail, no network.
"""
from __future__ import annotations

import importlib.util
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.bulletin_intelligence import auth as bulletin_auth
from app.core import security
from app.core.database import get_db

pytestmark = [pytest.mark.regression, pytest.mark.security]

PKG = Path(__file__).resolve().parents[1] / "app" / "bulletin_intelligence"
QA_PATH = "/api/v1/bulletin/briefings/{briefing_id}/excel-qa"


def _load_download_routes(flag: bool):
    saved = bulletin_auth.BULLETIN_AUTH_ENABLED
    bulletin_auth.BULLETIN_AUTH_ENABLED = flag
    name = f"app.bulletin_intelligence._qa_copy_{int(flag)}"
    spec = importlib.util.spec_from_file_location(name, PKG / "bulletin_download_routes.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(name, None)
        bulletin_auth.BULLETIN_AUTH_ENABLED = saved
    for route in module.router.routes:
        if route.path == QA_PATH:
            return route
    raise AssertionError("QA workbook route not found")


class _Users:
    def __init__(self):
        self.rows = {}

    def token(self, role, *, expired=False, revoked=False, **state):
        user_id = str(uuid.uuid4())
        self.rows[user_id] = SimpleNamespace(
            id=user_id, role=role, is_active=state.get("is_active", True),
            status=state.get("status", "active"),
            tokens_revoked_at=(datetime.utcnow() + timedelta(seconds=5)) if revoked else None,
            email=f"{role}@users.test")
        data = {"sub": user_id, "role": role, "email": f"{role}@users.test"}
        if not expired:
            return security.create_access_token(data)
        saved = security.ACCESS_EXPIRE_NORMAL
        security.ACCESS_EXPIRE_NORMAL = timedelta(seconds=-120)
        try:
            return security.create_access_token(data)
        finally:
            security.ACCESS_EXPIRE_NORMAL = saved


@pytest.fixture(params=[True, False], ids=["flag_on", "flag_off"])
def gate(request):
    route = _load_download_routes(request.param)
    users = _Users()

    class _Session:
        async def execute(self, statement):
            wanted = str(statement.compile().params.get("id_1"))
            return SimpleNamespace(scalar_one_or_none=lambda: users.rows.get(wanted))

    async def _fake_db():
        yield _Session()

    api = FastAPI()
    api.dependency_overrides[get_db] = _fake_db

    async def _handler_not_run():
        return {"guard": "passed"}

    api.add_api_route(QA_PATH, _handler_not_run, methods=["GET"],
                      dependencies=list(route.dependencies))
    with TestClient(api) as http:
        yield SimpleNamespace(http=http, users=users, route=route)


def _get(gate, token=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return gate.http.get(QA_PATH.replace("{briefing_id}", "x"), headers=headers)


def test_the_route_declares_the_viewer_floor_whatever_the_flag(gate):
    floors = [getattr(d.dependency, "minimum_role", None) for d in gate.route.dependencies]
    assert floors == ["viewer"]


def test_anonymous_is_refused(gate):
    assert _get(gate).status_code == 401


def test_an_expired_token_is_refused(gate):
    assert _get(gate, gate.users.token("viewer", expired=True)).status_code == 401


def test_a_revoked_session_is_refused(gate):
    assert _get(gate, gate.users.token("viewer", revoked=True)).status_code == 401


def test_a_garbage_token_is_refused(gate):
    assert _get(gate, "not-a-token").status_code == 401


def test_an_unrecognised_role_is_refused(gate):
    assert _get(gate, gate.users.token("not_a_role")).status_code == 403


def test_a_disabled_account_is_refused(gate):
    assert _get(gate, gate.users.token("viewer", status="disabled")).status_code == 403


@pytest.mark.parametrize("role", ["viewer", "contributor", "admin"])
def test_an_authorised_account_is_let_through(gate, role):
    r = _get(gate, gate.users.token(role))
    assert r.status_code == 200 and r.json() == {"guard": "passed"}


def test_the_running_app_refuses_anonymous_whatever_the_flag(client):
    r = client.get("/api/v1/bulletin/briefings/does-not-exist/excel-qa")
    assert r.status_code == 401


def test_the_public_workbook_stays_public(client):
    r = client.get("/api/v1/bulletin/briefings/does-not-exist/excel")
    assert r.status_code not in (401, 403)


# ── get_today_briefing: the Eastern date of generated_at ─────────────────────
UTC = timezone.utc


@pytest.fixture
def today_engine(monkeypatch):
    from app.bulletin_intelligence import engine

    monkeypatch.setattr(engine, "_briefings", {})

    class _Clock(datetime):
        instant = datetime(2026, 12, 8, 0, 30, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz) if tz else cls.instant.replace(tzinfo=None)

    monkeypatch.setattr(engine, "datetime", _Clock)

    def at(instant):
        monkeypatch.setattr(_Clock, "instant", instant)

    def add(briefing_id, generated_at):
        engine._briefings[briefing_id] = engine.Briefing(
            briefing_id=briefing_id, agency_id="fcc", briefing_date="synthetic",
            status="delivered", html_content="<html></html>", article_count=1,
            topic_counts={}, generated_at=generated_at.isoformat())

    return SimpleNamespace(engine=engine, at=at, add=add)


def test_the_morning_briefing_is_still_today_in_the_evening(today_engine):
    # 00:06 ET Dec 7 delivery; asked at 19:30 ET Dec 7 (00:30 UTC Dec 8).
    today_engine.add("fcc_20261207_050100", datetime(2026, 12, 7, 5, 6, tzinfo=UTC))
    today_engine.at(datetime(2026, 12, 8, 0, 30, tzinfo=UTC))
    found = today_engine.engine.get_today_briefing("fcc")
    assert found and found["briefing_id"] == "fcc_20261207_050100"


def test_after_midnight_eastern_yesterdays_briefing_is_not_today(today_engine):
    today_engine.add("fcc_20261207_050100", datetime(2026, 12, 7, 5, 6, tzinfo=UTC))
    today_engine.at(datetime(2026, 12, 8, 5, 0, 30, tzinfo=UTC))  # 00:00:30 ET Dec 8
    assert today_engine.engine.get_today_briefing("fcc") is None


def test_an_evening_briefing_with_a_utc_tomorrow_id_is_today(today_engine):
    today_engine.add("fcc_20261208_003041", datetime(2026, 12, 8, 0, 35, tzinfo=UTC))
    today_engine.at(datetime(2026, 12, 8, 3, 0, tzinfo=UTC))      # 22:00 ET Dec 7
    found = today_engine.engine.get_today_briefing("fcc")
    assert found and found["briefing_id"] == "fcc_20261208_003041"


@pytest.mark.parametrize("generated,asked,expected", [
    # DST starts 2026-03-08 02:00 EST: 23:30 EST Mar 7 is still Mar 7.
    (datetime(2026, 3, 8, 4, 30, tzinfo=UTC), datetime(2026, 3, 8, 4, 45, tzinfo=UTC), True),
    (datetime(2026, 3, 8, 4, 30, tzinfo=UTC), datetime(2026, 3, 8, 5, 30, tzinfo=UTC), False),
    # DST ends 2026-11-01 02:00 EDT: 23:30 EST Nov 1 = 04:30 UTC Nov 2.
    (datetime(2026, 11, 1, 4, 30, tzinfo=UTC), datetime(2026, 11, 2, 4, 30, tzinfo=UTC), True),
    (datetime(2026, 11, 1, 3, 30, tzinfo=UTC), datetime(2026, 11, 2, 4, 30, tzinfo=UTC), False),
])
def test_daylight_saving_days(today_engine, generated, asked, expected):
    today_engine.add("fcc_synthetic", generated)
    today_engine.at(asked)
    assert (today_engine.engine.get_today_briefing("fcc") is not None) is expected


def test_the_newest_briefing_wins_by_instant_not_by_string(today_engine):
    """Review (Codex, #298): sorting the raw strings put 20:00+00:00 ahead of
    16:00-05:00 (21:00 UTC), which is an hour newer."""
    from datetime import timedelta as _td
    eastern = timezone(_td(hours=-5))
    today_engine.add("fcc_older", datetime(2026, 12, 7, 20, 0, tzinfo=UTC))
    today_engine.add("fcc_newer", datetime(2026, 12, 7, 16, 0, tzinfo=eastern))
    today_engine.at(datetime(2026, 12, 7, 22, 0, tzinfo=UTC))
    found = today_engine.engine.get_today_briefing("fcc")
    assert found and found["briefing_id"] == "fcc_newer"


def test_an_alert_logged_without_a_key_is_not_suppressed_later(monkeypatch):
    """Review (Codex, #298): with no SENDGRID_API_KEY the de-duplication slot was
    kept, so once a key existed the same reason stayed silent all day. Mocked
    transport only: nothing leaves the process."""
    import asyncio

    from app.bulletin_intelligence import scheduler

    monkeypatch.setattr(scheduler, "_alerted", set())
    posted = []

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, **kwargs):
            posted.append(kwargs["json"]["subject"])
            return SimpleNamespace(raise_for_status=lambda: None)

    monkeypatch.setattr(scheduler.httpx, "AsyncClient", _Client)
    monkeypatch.delenv("SENDGRID_API_KEY", raising=False)
    asyncio.run(scheduler.send_alert("synthetic subject", "body", reason_key="synthetic-reason"))
    assert posted == []
    monkeypatch.setenv("SENDGRID_API_KEY", "synthetic-not-a-key")
    asyncio.run(scheduler.send_alert("synthetic subject", "body", reason_key="synthetic-reason"))
    assert posted == ["synthetic subject"]
    asyncio.run(scheduler.send_alert("synthetic subject", "body", reason_key="synthetic-reason"))
    assert posted == ["synthetic subject"]  # sent once: now de-duplicated

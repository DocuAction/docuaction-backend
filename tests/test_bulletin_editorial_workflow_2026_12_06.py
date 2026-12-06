"""FCC Bulletin editorial workflow.

WORKFLOW INVENTORY (read from the code on 2026-12-06, not from a design)

  Briefing.status values that the code writes or reads
    delivered          written by every collection cycle. The bulletin is a
                       live feed: a briefing is viewable the moment it is built.
    pending_approval   legacy. Nothing writes it now. `hydrate_from_store`
                       rewrites any stored one to `delivered`. GET /queue lists
                       briefings in this state, so the queue is empty in normal
                       running.
    error              written by POST /briefings/{id}/approve when the mail
                       provider refuses the send.

  Transitions and the routes that cause them
    collect            POST /run, /run/{a}/sync, /collect, /collect/{a}, GET /today
                       -> new briefing, status delivered
    approve            POST /briefings/{id}/approve (qalead)
                       -> delivered | error, stamps approved_at; delivered_at
                          only when the e-mail went out
    send               POST /send/{agency}/{id} (qalead, rate limited)
                       -> stamps delivered_at and delivery_recipients; status untouched
    review upload      POST /upload-reviewed/{id} (admin), dry run by default
                       -> edits article title and summary in the archive
    regenerate         POST /regenerate/{id} (admin) -> reclassify and resummarise
    purge              POST /admin/purge-articles?confirm=PURGE_ARCHIVE (admin)

  There is no per-article approve, reject or publish route. An article is
  "rejected" by the deterministic rules in editorial_rules.py during a cycle,
  and the reason is written to the editor audit log (editor_audit.py).

No network and no database. Mail is never sent: with no provider key the send
path reports `dry_run`, and where a provider answer is needed it is a mock.
"""
from __future__ import annotations

import io
import os
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.bulletin_intelligence.auth import BULLETIN_AUTH_ENABLED
from bulletin_regression_support_2026_12_06 import (  # noqa: F401  (fixtures)
    bulletin_state, install_mock_transport, make_article, make_briefing)

pytestmark = pytest.mark.usefixtures("no_outbound_network")

needs_open_routes = pytest.mark.skipif(
    BULLETIN_AUTH_ENABLED,
    reason="BULLETIN_AUTH_ENABLED is on: these requests carry no credential. The "
           "guards themselves are covered in test_bulletin_routes_rbac_2026_12_06.py")

NOW = datetime(2026, 12, 4, 18, 0, tzinfo=timezone.utc)
B = "/api/v1/bulletin"


class Art:
    """A minimal article the rules can read and mark."""

    def __init__(self, title="FCC item", outlet="Synthetic Wire",
                 url="https://news.feeds.test/x", published_at=None, summary="",
                 full_text="", is_paywalled=False, article_id=None, provider="RSS"):
        self.title, self.outlet, self.url = title, outlet, url
        self.published_at = NOW.isoformat() if published_at is None else published_at
        self.summary, self.full_text = summary, full_text
        self.is_paywalled = is_paywalled
        self.article_id = article_id or title
        self.provider = provider


# ── editorial_rules: subscription flag ───────────────────────────────────────
def test_subscription_outlets_are_flagged_once():
    from app.bulletin_intelligence import editorial_rules as ed

    arts = [Art(outlet="The Wall Street Journal"), Art(outlet="LAW360"),
            Art(outlet="Politico Pro  "), Art(outlet="Synthetic Wire"),
            Art(outlet="Bloomberg Law", is_paywalled=True)]
    assert ed.flag_subscriptions(arts) == 3
    assert [a.is_paywalled for a in arts] == [True, True, True, False, True]
    assert ed.flag_subscriptions(arts) == 0, "already-flagged articles are not recounted"


# ── editorial_rules: FCC.gov cap ─────────────────────────────────────────────
def test_fcc_gov_content_is_capped_at_one_item_and_no_blog_or_fact_sheet():
    from app.bulletin_intelligence import editorial_rules as ed

    release_1 = Art("FCC release one", url="https://www.fcc.gov/document/one")
    release_2 = Art("FCC release two", url="https://www.fcc.gov/document/two")
    blog = Art("Chair's blog on spectrum", url="https://www.fcc.gov/news-events/blog/x")
    fact_sheet = Art("Fact Sheet: synthetic item", url="https://www.fcc.gov/document/fs")
    by_outlet = Art("FCC by outlet name", outlet="FCC", url="https://mirror.feeds.test/y")
    external_1 = Art("Wire story one", url="https://wire.feeds.test/1")
    external_2 = Art("Wire story two", url="https://wire.feeds.test/2")

    kept = ed.enforce_fccgov_cap([blog, fact_sheet, external_1, release_1, release_2,
                                  by_outlet, external_2])
    assert kept == [external_1, release_1, external_2], \
        "one FCC.gov item, first in rank order; external coverage untouched and in order"
    assert ed.MAX_FCCGOV == 1 and ed.MAX_FCC_BLOG == 0 and ed.MAX_FCC_FACTSHEET == 0


# ── editorial_rules: freshness ───────────────────────────────────────────────
def _ago(**kw) -> str:
    return (NOW - timedelta(**kw)).isoformat()


def test_freshness_applies_the_editorial_window():
    from app.bulletin_intelligence import editorial_rules as ed

    inside, edge, outside = (Art("in", published_at=_ago(hours=23)),
                             Art("edge", published_at=_ago(hours=24)),
                             Art("out", published_at=_ago(hours=25)))
    assert ed.enforce_freshness([inside, edge, outside], 24, NOW) == [inside, edge]


def test_freshness_hard_rail_applies_inside_a_wide_window():
    from app.bulletin_intelligence import editorial_rules as ed

    recent, old = Art("recent", published_at=_ago(hours=47)), Art("old", published_at=_ago(hours=49))
    assert ed.enforce_freshness([recent, old], 72, NOW) == [recent], \
        "a 72 hour Monday window still stops at the 48 hour rail"
    assert ed.enforce_freshness([recent, old], 72, NOW, hard_max_age_hours=96) == [recent, old]
    assert ed.HARD_MAX_AGE_HOURS == int(os.getenv("BULLETIN_HARD_MAX_AGE_HOURS", "48"))


def test_freshness_rejects_future_dates_but_tolerates_clock_skew():
    from app.bulletin_intelligence import editorial_rules as ed

    skew = Art("skew", published_at=(NOW + timedelta(hours=5)).isoformat())
    future = Art("future", published_at=(NOW + timedelta(hours=7)).isoformat())
    assert ed.enforce_freshness([skew, future], 24, NOW) == [skew]


def test_undated_articles_are_kept_and_marked_for_a_human():
    from app.bulletin_intelligence import editorial_rules as ed

    missing, garbage, none = Art("m", published_at=""), Art("g", published_at="soon"), Art("n")
    none.published_at = None
    kept = ed.enforce_freshness([missing, garbage, none], 24, NOW)
    assert kept == [missing, garbage, none]
    assert (missing.date_status, missing.date_status_reason) == (ed.DATE_UNKNOWN, "missing")
    assert (garbage.date_status, garbage.date_status_reason) == (ed.DATE_UNKNOWN, "unparseable")
    assert none.date_status == ed.DATE_UNKNOWN


def test_freshness_reads_rss_and_iso_dates_alike():
    from app.bulletin_intelligence import editorial_rules as ed

    rfc = Art("rfc", published_at="Fri, 04 Dec 2026 12:00:00 GMT")
    iso_z = Art("iso", published_at="2026-12-04T12:00:00Z")
    naive = Art("naive", published_at="2026-12-04T12:00:00")
    stale = Art("stale", published_at="Tue, 01 Dec 2026 12:00:00 GMT")
    assert ed.enforce_freshness([rfc, iso_z, naive, stale], 24, NOW) == [rfc, iso_z, naive]


# ── editorial_rules: corporate announcements ─────────────────────────────────
@pytest.mark.parametrize("title,summary,noise", [
    ("Synthetic Mobile appoints new CFO", "A leadership change at the carrier.", True),
    ("Synthetic Mobile posts quarterly earnings", "Revenue rose.", True),
    ("Synthetic Mobile unveils unlimited plan", "Now available nationwide.", True),
    ("FCC approves Synthetic Mobile spectrum transfer as it appoints new CFO", "", False),
    ("Synthetic Mobile names chief executive amid merger review", "", False),
    ("Commissioner outlines robocall enforcement priorities", "", False),
    ("Storm knocks out service in three counties", "Crews are restoring coverage.", False),
    ("", "", False),
])
def test_corporate_announcements_need_an_fcc_nexus(title, summary, noise):
    from app.bulletin_intelligence import editorial_rules as ed

    assert ed.is_corporate_noise(Art(title, summary=summary)) is noise


def test_corporate_filter_splits_and_never_loses_an_article(monkeypatch):
    from app.bulletin_intelligence import editorial_rules as ed

    noise = Art("Synthetic Mobile appoints new CFO")
    news = Art("FCC opens synthetic docket")

    class Broken:
        @property
        def title(self):
            raise RuntimeError("synthetic attribute failure")

    broken = Broken()
    monkeypatch.setattr(ed, "EDITORIAL_STRICT", True)
    kept, rejected = ed.filter_corporate_noise([noise, news, broken])
    assert kept == [news, broken] and rejected == [noise]

    monkeypatch.setattr(ed, "EDITORIAL_STRICT", False)
    assert ed.filter_corporate_noise([noise, news]) == ([noise, news], [])


def test_the_rules_run_in_order_flag_freshness_cap_noise(monkeypatch):
    from app.bulletin_intelligence import editorial_rules as ed

    monkeypatch.setattr(ed, "EDITORIAL_STRICT", True)
    paywalled = Art("FCC story behind a paywall", outlet="Law360", published_at=_ago(hours=2))
    stale = Art("FCC stale story", published_at=_ago(hours=80))
    fcc_1 = Art("FCC release one", url="https://www.fcc.gov/document/1", published_at=_ago(hours=3))
    fcc_2 = Art("FCC release two", url="https://www.fcc.gov/document/2", published_at=_ago(hours=3))
    noise = Art("Synthetic Mobile appoints new CFO", published_at=_ago(hours=1))

    kept = ed.apply_editorial_rules([paywalled, stale, fcc_1, fcc_2, noise], 24, NOW)
    assert kept == [paywalled, fcc_1]
    assert paywalled.is_paywalled is True


# ── editor_audit: the record of what was removed and why ─────────────────────
def test_editor_audit_names_every_removed_article_with_its_reason():
    from app.bulletin_intelligence import editor_audit as ea

    kept = Art("FCC kept story", provider="RSS")
    dup = Art("FCC duplicate story", provider="GDELT")
    noise = Art("Synthetic Mobile appoints new CFO", provider="NewsAPI.ai")
    blocked = Art("FCC story on excluded outlet", provider="Talkwalker")
    report = ea.build_report("fcc", [kept, dup, noise, blocked], [kept, noise], [kept],
                             [kept], {"Duplicate": [dup], "Corporate Noise": [noise],
                                      "Non-FCC (blocked domain)": [blocked]})

    for heading in ("SECTION 1 — ARTICLES COLLECTED", "SECTION 2 — ARTICLES REMOVED",
                    "SECTION 3 — HIGH PRIORITY ARTICLES", "SECTION 4 — COVERAGE GAP",
                    "SECTION 5 — EDITORIAL QUEUE"):
        assert heading in report
    assert "agency=fcc" in report
    assert "Total collected (post domain-exclusion): 4" in report
    assert "Unique after dedup: 2   Classified: 1   In briefing: 1" in report
    assert "Total removed: 3" in report
    assert "- FCC duplicate story  | provider=GDELT | reason=Duplicate" in report
    assert "reason=Corporate Noise" in report and "reason=Non-FCC (blocked domain)" in report
    removed_section = report.split("SECTION 2")[1].split("SECTION 3")[0]
    assert "FCC kept story" not in removed_section


def test_editor_audit_buckets_providers():
    from app.bulletin_intelligence.editor_audit import _bucket

    assert [_bucket(p) for p in ("Talkwalker", "NewsAPI.ai", "Event Registry", "rss",
                                 "FCC.gov", "GDELT", "Perigon", "", None)] == [
        "Talkwalker", "NewsAPI.ai", "Event Registry", "RSS", "Government", "GDELT",
        "Other", "Other", "Other"]


def test_editor_audit_appends_to_a_dated_file_and_never_raises(tmp_path, monkeypatch):
    from app.bulletin_intelligence import editor_audit as ea

    monkeypatch.setattr(ea, "AUDIT_ENABLED", True)
    monkeypatch.setattr(ea, "AUDIT_DIR", str(tmp_path / "audit"))
    a = Art("FCC kept story")
    first = ea.write_editor_audit("fcc", [a], [a], [a], [a], {})
    second = ea.write_editor_audit("fcc", [a], [a], [a], [a], None)
    assert first == second and os.path.basename(first) == (
        f"FCC_BULLETIN_EDITOR_AUDIT_{datetime.now().strftime('%Y%m%d')}.log")
    text = open(first, encoding="utf-8").read()
    assert text.count("FCC BULLETIN — EDITOR AUDIT") == 2, "the log is appended, not replaced"

    monkeypatch.setattr(ea, "AUDIT_ENABLED", False)
    assert ea.write_editor_audit("fcc", [a], [a], [a], [a], {}) is None

    # A path that cannot be a directory: the audit is skipped, the caller is not failed.
    monkeypatch.setattr(ea, "AUDIT_ENABLED", True)
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x")
    monkeypatch.setattr(ea, "AUDIT_DIR", str(blocker))
    assert ea.write_editor_audit("fcc", [a], [a], [a], [a], {}) is None


# ── Workflow state: queue, legacy migration ──────────────────────────────────
@needs_open_routes
def test_queue_lists_only_briefings_pending_approval_for_that_agency(client, bulletin_state):
    engine = bulletin_state
    a = make_article(engine, 1)
    engine._briefings.update({
        "fcc_live": make_briefing(engine, "fcc_live", [a], status="delivered"),
        "fcc_pending": make_briefing(engine, "fcc_pending", [a], status="pending_approval"),
        "fcc_error": make_briefing(engine, "fcc_error", [a], status="error"),
        "other_pending": make_briefing(engine, "other_pending", [a], agency_id="synth_other",
                                       status="pending_approval"),
    })
    body = client.get(f"{B}/queue/fcc").json()
    assert body["agency_id"] == "fcc" and body["pending_count"] == 1
    assert [b["briefing_id"] for b in body["briefings"]] == ["fcc_pending"]
    assert set(body["briefings"][0]) == {"briefing_id", "briefing_date", "status",
                                         "article_count", "topic_counts", "generated_at"}
    assert client.get(f"{B}/queue/synth_other").json()["pending_count"] == 1
    assert client.get(f"{B}/queue/nobody").json() == {
        "agency_id": "nobody", "pending_count": 0, "briefings": []}


async def test_hydration_moves_legacy_pending_briefings_to_live(bulletin_state, monkeypatch):
    from dataclasses import asdict

    from app.bulletin_intelligence import bulletin_store

    engine = bulletin_state
    art = make_article(engine, 1)
    stored_pending = asdict(make_briefing(engine, "fcc_20260601_000100", [art],
                                          status="pending_approval"))
    stored_live = asdict(make_briefing(engine, "fcc_20260602_000100", [art]))
    stored_article = dict(asdict(art), a_field_from_a_newer_build="ignored")
    resaved = []
    stored_briefings = {b["briefing_id"]: b for b in (stored_pending, stored_live)}

    async def _load_all():
        return ([stored_article, {"no_article_id": True}],
                list(stored_briefings.values()) + [{"briefing_id": "broken"}])

    async def _save_briefing(row):
        resaved.append(row["briefing_id"])
        stored_briefings[row["briefing_id"]] = dict(row)
        return True

    monkeypatch.setattr(bulletin_store, "load_all", _load_all)
    monkeypatch.setattr(bulletin_store, "save_briefing", _save_briefing)

    result = await engine.hydrate_from_store()
    assert result == {"articles": 1, "briefings": 2, "migrated_to_live": 1}
    assert engine._briefings["fcc_20260601_000100"].status == "delivered"
    assert resaved == ["fcc_20260601_000100"], "only the migrated briefing is rewritten"
    assert engine._articles[art.article_id].title == art.title
    assert engine.get_editorial_queue("fcc") == []

    resaved.clear()
    again = await engine.hydrate_from_store()
    assert again["migrated_to_live"] == 0 and resaved == [], "the migration is idempotent"


# ── Approve ──────────────────────────────────────────────────────────────────
@needs_open_routes
def test_approve_unknown_briefing_is_404(client, bulletin_state):
    assert client.post(f"{B}/briefings/does-not-exist/approve").status_code == 404


@needs_open_routes
def test_approve_without_a_mail_key_is_a_dry_run_and_marks_the_briefing_live(
        client, bulletin_state, monkeypatch):
    engine = bulletin_state
    monkeypatch.setattr(engine, "SENDGRID_KEY", "")
    recorder = install_mock_transport(monkeypatch, lambda r: httpx.Response(500))
    art = make_article(engine, 1)
    engine._briefings["fcc_p"] = make_briefing(engine, "fcc_p", [art],
                                               status="pending_approval")

    r = client.post(f"{B}/briefings/fcc_p/approve")
    assert r.status_code == 200
    body = r.json()
    assert body["briefing_id"] == "fcc_p" and body["status"] == "delivered"
    assert body["delivery"] == {"status": "dry_run", "recipients": 1,
                                "recipient_source": "agency_config_store_down"}
    briefing = engine._briefings["fcc_p"]
    assert briefing.status == "delivered" and briefing.approved_at
    assert briefing.delivered_at == "", "a dry run sends nothing, so it claims no delivery"
    assert recorder.requests == [], "no mail provider call is made without a key"
    assert client.get(f"{B}/queue/fcc").json()["pending_count"] == 0


@needs_open_routes
def test_approve_records_error_when_the_mail_provider_refuses(
        client, bulletin_state, monkeypatch):
    engine = bulletin_state
    monkeypatch.setattr(engine, "SENDGRID_KEY", "synthetic-not-a-real-key")
    recorder = install_mock_transport(monkeypatch, lambda r: httpx.Response(503))
    engine._briefings["fcc_p"] = make_briefing(
        engine, "fcc_p", [make_article(engine, 1)], status="pending_approval")

    r = client.post(f"{B}/briefings/fcc_p/approve")
    assert r.status_code == 200
    assert r.json()["status"] == "error" and r.json()["delivery"]["status"] == "error"
    assert engine._briefings["fcc_p"].status == "error"
    assert [str(q.url) for q in recorder.requests] == ["https://api.sendgrid.com/v3/mail/send"]


# DEFECT B-1 (2026-12-06), fixed the same day: approve_and_deliver stamped
# delivered_at whatever the send did, so a failed send was stored, and shown, as
# delivered. The rule now: a delivery time is recorded only when the send went
# out. Every reader of the field (history, live feed, briefing detail, the ops
# console and delivery dashboard in the frontend) treats it as "set or not set",
# and "not set" is already the state of every briefing that was never e-mailed.
def _pending(engine):
    engine._briefings["fcc_p"] = make_briefing(
        engine, "fcc_p", [make_article(engine, 1)], status="pending_approval")
    return engine._briefings["fcc_p"]


def _refuse(request):
    return httpx.Response(503)


def _accept(request):
    return httpx.Response(202)


def _times_out(request):
    raise httpx.ConnectTimeout("synthetic timeout", request=request)


@needs_open_routes
@pytest.mark.parametrize("handler", [_refuse, _times_out], ids=["refused", "timed out"])
def test_a_failed_approve_does_not_claim_a_delivery_time(
        client, bulletin_state, monkeypatch, handler):
    engine = bulletin_state
    monkeypatch.setattr(engine, "SENDGRID_KEY", "synthetic-not-a-real-key")
    install_mock_transport(monkeypatch, handler)
    briefing = _pending(engine)
    body = client.post(f"{B}/briefings/fcc_p/approve").json()
    assert body["status"] == "error" and body["delivery"]["status"] == "error"
    assert body["delivery"]["error"], "the reason is returned to the caller"
    assert briefing.status == "error"
    assert briefing.delivered_at == ""
    assert briefing.approved_at, "the approval itself is still recorded"


@needs_open_routes
def test_an_approve_with_no_recipients_does_not_claim_a_delivery_time(
        client, bulletin_state, monkeypatch):
    engine = bulletin_state
    monkeypatch.setattr(engine, "SENDGRID_KEY", "synthetic-not-a-real-key")
    recorder = install_mock_transport(monkeypatch, _accept)

    async def _nobody(agency):
        return [], "synthetic_empty"

    monkeypatch.setattr(engine, "resolve_recipients", _nobody)
    briefing = _pending(engine)
    body = client.post(f"{B}/briefings/fcc_p/approve").json()
    assert body["delivery"]["status"] == "error" and recorder.requests == []
    assert briefing.status == "error" and briefing.delivered_at == ""


@needs_open_routes
def test_a_successful_approve_records_the_delivery_time(client, bulletin_state, monkeypatch):
    engine = bulletin_state
    monkeypatch.setattr(engine, "SENDGRID_KEY", "synthetic-not-a-real-key")
    recorder = install_mock_transport(monkeypatch, _accept)
    briefing = _pending(engine)
    before = engine._now()
    body = client.post(f"{B}/briefings/fcc_p/approve").json()
    assert body["status"] == "delivered" and body["delivery"]["status"] == "delivered"
    assert len(recorder.requests) == 1
    assert briefing.status == "delivered"
    assert before <= briefing.delivered_at <= engine._now()
    assert briefing.approved_at


@needs_open_routes
def test_a_failed_second_approve_keeps_the_time_of_the_send_that_did_go_out(
        client, bulletin_state, monkeypatch):
    """Sent once, approved again, and the second send fails: the first delivery
    did happen, so its time stays; the status says the latest attempt failed."""
    engine = bulletin_state
    monkeypatch.setattr(engine, "SENDGRID_KEY", "synthetic-not-a-real-key")
    install_mock_transport(monkeypatch, _refuse)
    briefing = _pending(engine)
    briefing.delivered_at = "2026-12-05T05:01:00+00:00"
    client.post(f"{B}/briefings/fcc_p/approve")
    assert briefing.status == "error"
    assert briefing.delivered_at == "2026-12-05T05:01:00+00:00"


@needs_open_routes
def test_every_reader_shows_a_failed_approve_as_not_delivered(
        client, bulletin_state, monkeypatch):
    engine = bulletin_state
    monkeypatch.setattr(engine, "SENDGRID_KEY", "synthetic-not-a-real-key")
    install_mock_transport(monkeypatch, _refuse)
    _pending(engine)
    assert client.post(f"{B}/briefings/fcc_p/approve").status_code == 200

    history = client.get(f"{B}/history/fcc")
    assert history.status_code == 200
    row = next(b for b in history.json()["briefings"] if b["briefing_id"] == "fcc_p")
    assert row["status"] == "error" and not row.get("delivered_at")

    detail = client.get(f"{B}/briefings/fcc_p")
    assert detail.status_code == 200
    assert detail.json()["status"] == "error" and detail.json()["delivered_at"] == ""

    from app.bulletin_intelligence import routes
    summary = routes._briefing_summary(detail.json())
    assert summary["delivered_at"] == "" and summary["status"] == "error"
    assert routes._briefing_summary({"briefing_id": "fcc_old"})["delivered_at"] == "",         "a stored row without the field reads as not delivered"

    for path in (f"{B}/latest/fcc", f"{B}/briefings/fcc_p/preview"):
        assert client.get(path).status_code < 500, path


@needs_open_routes
def test_every_reader_shows_a_successful_approve_as_delivered(
        client, bulletin_state, monkeypatch):
    engine = bulletin_state
    monkeypatch.setattr(engine, "SENDGRID_KEY", "synthetic-not-a-real-key")
    install_mock_transport(monkeypatch, _accept)
    _pending(engine)
    client.post(f"{B}/briefings/fcc_p/approve")
    row = next(b for b in client.get(f"{B}/history/fcc").json()["briefings"]
               if b["briefing_id"] == "fcc_p")
    assert row["status"] == "delivered" and row["delivered_at"]
    assert client.get(f"{B}/briefings/fcc_p").json()["delivered_at"] == row["delivered_at"]


# ── Send ─────────────────────────────────────────────────────────────────────
@needs_open_routes
def test_send_refuses_a_briefing_that_belongs_to_another_agency(
        client, bulletin_state, monkeypatch):
    engine = bulletin_state
    monkeypatch.setattr(engine, "SENDGRID_KEY", "")
    engine._briefings["other_b"] = make_briefing(
        engine, "other_b", [make_article(engine, 1, agency_id="synth_other")],
        agency_id="synth_other")
    assert client.post(f"{B}/send/fcc/other_b").status_code == 404
    assert client.post(f"{B}/send/fcc/does-not-exist").status_code == 404
    assert engine._briefings["other_b"].delivered_at == ""


@needs_open_routes
def test_send_without_a_mail_key_is_a_dry_run_and_changes_nothing(
        client, bulletin_state, monkeypatch):
    engine = bulletin_state
    monkeypatch.setattr(engine, "SENDGRID_KEY", "")
    monkeypatch.delenv("EMAIL_TEMPLATE_VERSION", raising=False)
    recorder = install_mock_transport(monkeypatch, lambda r: httpx.Response(500))
    engine._briefings["fcc_b"] = make_briefing(engine, "fcc_b", [make_article(engine, 1)])

    r = client.post(f"{B}/send/fcc/fcc_b")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "dry_run" and body["briefing_id"] == "fcc_b"
    assert body["recipients"] == 1
    assert body["recipient_source"] == "agency_config_store_down"
    assert body["template_version"] == "classic"
    assert body["subject"] == "FCC Daily Briefing — December 4, 2026"
    assert body["preview_url"].endswith("/api/v1/bulletin/briefings/fcc_b/preview")
    assert recorder.requests == []
    assert engine._briefings["fcc_b"].delivered_at == ""


@needs_open_routes
def test_send_with_no_recipients_is_refused(client, bulletin_state, monkeypatch):
    engine = bulletin_state
    monkeypatch.setattr(engine, "SENDGRID_KEY", "")
    monkeypatch.setattr(engine.get_agency("synth_other"), "distribution_list", [])
    engine._briefings["other_b"] = make_briefing(
        engine, "other_b", [make_article(engine, 1, agency_id="synth_other")],
        agency_id="synth_other")
    r = client.post(f"{B}/send/synth_other/other_b")
    assert r.status_code == 400
    assert "No recipients" in r.text


@needs_open_routes
def test_send_posts_once_to_the_configured_list_and_records_the_delivery(
        client, bulletin_state, monkeypatch):
    import json

    engine = bulletin_state
    monkeypatch.setattr(engine, "SENDGRID_KEY", "synthetic-not-a-real-key")
    monkeypatch.setattr(engine.get_agency("synth_other"), "distribution_list",
                        ["first@feeds.test", "second@feeds.test"])
    recorder = install_mock_transport(monkeypatch, lambda r: httpx.Response(202))
    art = make_article(engine, 1, agency_id="synth_other")
    engine._articles[art.article_id] = art
    engine._briefings["other_b"] = make_briefing(engine, "other_b", [art],
                                                 agency_id="synth_other")

    r = client.post(f"{B}/send/synth_other/other_b?template_version=modern")
    assert r.status_code == 200
    assert r.json()["status"] == "delivered" and r.json()["recipients"] == 2
    assert r.json()["template_version"] == "modern"
    assert "template_requested" not in r.json()
    assert len(recorder.requests) == 1
    sent = json.loads(recorder.requests[0].content)
    assert sent["personalizations"] == [{"to": [{"email": "first@feeds.test"},
                                                {"email": "second@feeds.test"}]}]
    assert sent["content"][0]["type"] == "text/html"
    assert art.title in sent["content"][0]["value"], "the modern body carries the article list"
    briefing = engine._briefings["other_b"]
    assert briefing.delivered_at and briefing.delivery_recipients == 2
    assert briefing.status == "delivered"


@needs_open_routes
def test_send_falls_back_to_the_classic_body_when_the_articles_are_gone(
        client, bulletin_state, monkeypatch):
    """A briefing whose stories have left the archive still sends, and says so."""
    engine = bulletin_state
    monkeypatch.setattr(engine, "SENDGRID_KEY", "")
    engine._briefings["other_b"] = make_briefing(
        engine, "other_b", [make_article(engine, 1, agency_id="synth_other")],
        agency_id="synth_other")
    body = client.post(f"{B}/send/synth_other/other_b?template_version=modern").json()
    assert body["status"] == "dry_run"
    assert body["template_version"] == "classic" and body["template_requested"] == "modern"
    assert "could not rehydrate articles" in body["template_fallback_reason"]


def test_an_unrecognised_template_name_falls_back_to_classic(monkeypatch):
    from app.bulletin_intelligence import engine

    monkeypatch.delenv("EMAIL_TEMPLATE_VERSION", raising=False)
    assert engine.email_template_version() == "classic"
    assert engine.email_template_version("modern") == "modern"
    assert engine.email_template_version("MODERN ") in ("modern", "classic")
    assert engine.email_template_version("fancy") == "classic"
    monkeypatch.setenv("EMAIL_TEMPLATE_VERSION", "modern")
    assert engine.email_template_version() == "modern"
    monkeypatch.setenv("EMAIL_TEMPLATE_VERSION", "typo")
    assert engine.email_template_version() == "classic"


# ── Reviewed workbook upload ─────────────────────────────────────────────────
def _workbook_for(engine, briefing_id, edit=None, drop_url=None, headers=None) -> bytes:
    from app.bulletin_intelligence.bulletin_download_routes import _briefing_articles
    from app.bulletin_intelligence.excel_export import create_bulletin_excel

    briefing, _agency, arts = _briefing_articles(briefing_id)
    wb = create_bulletin_excel(briefing, arts)
    ws = wb[wb.sheetnames[0]]
    cols = {c.value: c.column for c in ws[1]}
    for row in range(ws.max_row, 1, -1):
        url = ws.cell(row=row, column=cols["URL"]).value
        if drop_url and url == drop_url:
            ws.delete_rows(row)
            continue
        for field, value in (edit or {}).get(url, {}).items():
            ws.cell(row=row, column=cols[field], value=value)
    if headers:
        for col, name in enumerate(headers, 1):
            ws.cell(row=1, column=col, value=name)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _upload(client, briefing_id, data, name="reviewed.xlsx", **params):
    return client.post(
        f"{B}/upload-reviewed/{briefing_id}", params=params,
        files={"file": (name, data,
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})


@pytest.fixture
def reviewed(bulletin_state):
    engine = bulletin_state
    arts = [make_article(engine, n) for n in (1, 2, 3)]
    for a in arts:
        engine._articles[a.article_id] = a
    engine._briefings["fcc_r"] = make_briefing(engine, "fcc_r", arts)
    return engine, arts


SUMMARY_70_WORDS = " ".join(["reviewed"] * 70)


@needs_open_routes
def test_reviewed_upload_is_a_dry_run_by_default(client, reviewed):
    engine, arts = reviewed
    data = _workbook_for(engine, "fcc_r", edit={arts[0].url: {
        "Title": "FCC headline corrected by a reviewer", "Summary": SUMMARY_70_WORDS}})
    original = (arts[0].title, arts[0].summary)

    r = _upload(client, "fcc_r", data)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "validated" and body["dry_run"] is True
    assert body["parsed"]["count"] == 3 and body["parsed"]["duplicate_rows"] == 0
    assert body["diff"]["edited_count"] == 1 and body["diff"]["removed_count"] == 0
    assert body["diff"]["added_count"] == 0 and body["diff"]["unchanged_count"] == 2
    assert body["diff"]["edited"][0]["url"] == arts[0].url
    assert set(body["diff"]["edited"][0]["changes"]) == {"title", "summary"}
    assert (arts[0].title, arts[0].summary) == original, "a dry run changes nothing"


@needs_open_routes
def test_reviewed_upload_applies_title_and_summary_edits_when_asked(client, reviewed):
    engine, arts = reviewed
    data = _workbook_for(engine, "fcc_r", edit={arts[0].url: {
        "Title": "FCC headline corrected by a reviewer", "Summary": SUMMARY_70_WORDS}})
    untouched = (arts[1].title, arts[1].summary, arts[2].title, arts[2].summary)

    body = _upload(client, "fcc_r", data, dry_run="false").json()
    assert body["status"] == "applied" and body["articles_updated"] == 1
    assert engine._articles[arts[0].article_id].title == "FCC headline corrected by a reviewer"
    assert engine._articles[arts[0].article_id].summary == SUMMARY_70_WORDS
    assert (arts[1].title, arts[1].summary, arts[2].title, arts[2].summary) == untouched
    assert arts[0].url == "https://news.feeds.test/fcc/story-1", "the URL is the key, never edited"


@needs_open_routes
def test_rows_missing_from_an_upload_are_reported_and_left_in_place(client, reviewed):
    engine, arts = reviewed
    data = _workbook_for(engine, "fcc_r", drop_url=arts[2].url)

    body = _upload(client, "fcc_r", data, dry_run="false").json()
    assert body["diff"]["removed"] == [arts[2].url.lower()]
    assert body["deletions_skipped"] == 1 and "LEFT IN PLACE" in body["note"]
    assert arts[2].article_id in engine._articles


@needs_open_routes
def test_apply_deletions_currently_removes_nothing(client, reviewed):
    """Pins what the route does today, which is less than its docstring says.

    OBSERVATION B-2 (2026-12-06): `apply_deletions=true` is accepted and echoed
    but no article is removed. Preserving articles is the safe direction, so
    this is pinned rather than marked as a failure; the docstring and the
    behaviour should be reconciled by the owner.
    """
    engine, arts = reviewed
    data = _workbook_for(engine, "fcc_r", drop_url=arts[2].url)
    body = _upload(client, "fcc_r", data, dry_run="false", apply_deletions="true").json()
    assert body["apply_deletions"] is True and body["diff"]["removed_count"] == 1
    assert "deletions_skipped" not in body
    assert arts[2].article_id in engine._articles


@needs_open_routes
@pytest.mark.parametrize("name,data,fragment", [
    ("reviewed.csv", b"#,Category\n1,General\n", "Expected a .xlsx file"),
    ("reviewed.xlsx", b"", "Empty upload"),
    ("reviewed.xlsx", b"not a zip at all", "Not an .xlsx file"),
    ("reviewed.xlsx", b"PK\x03\x04 truncated", "Could not open the workbook"),
], ids=["wrong_extension", "empty", "renamed_csv", "corrupt_zip"])
def test_unusable_uploads_are_refused_with_a_reason(client, reviewed, name, data, fragment):
    engine, arts = reviewed
    before = [(a.title, a.summary) for a in arts]
    r = _upload(client, "fcc_r", data, name=name, dry_run="false")
    assert r.status_code == 400 and fragment in r.text
    assert [(a.title, a.summary) for a in arts] == before


@needs_open_routes
def test_reordered_columns_are_refused_rather_than_remapped(client, reviewed):
    from app.bulletin_intelligence.reviewed_upload import EXPECTED_HEADERS

    engine, arts = reviewed
    swapped = list(EXPECTED_HEADERS)
    i, j = swapped.index("Title"), swapped.index("Summary")
    swapped[i], swapped[j] = swapped[j], swapped[i]
    r = _upload(client, "fcc_r", _workbook_for(engine, "fcc_r", headers=swapped),
                dry_run="false")
    assert r.status_code == 400 and "out of order" in r.text


@needs_open_routes
def test_upload_for_an_unknown_briefing_is_404(client, reviewed):
    engine, _arts = reviewed
    assert _upload(client, "does-not-exist", _workbook_for(engine, "fcc_r")).status_code == 404


def test_reviewed_workbook_parser_reports_rows_it_cannot_use():
    from openpyxl import Workbook

    from app.bulletin_intelligence.reviewed_upload import (EXPECTED_HEADERS, UploadError,
                                                            parse_reviewed_workbook)

    def book(rows, header_at=1):
        wb = Workbook()
        ws = wb.active
        for _ in range(header_at - 1):
            ws.append(["Reviewer note above the table"])
        ws.append(EXPECTED_HEADERS)
        for r in rows:
            ws.append(r)
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()

    def row(n, url, summary="short"):
        return [n, "General", "12/04/2026", "Direct", f"Title {n}", summary, "Wire", "No",
                "High", url, "RSS"]

    parsed = parse_reviewed_workbook(book([
        row(1, "https://a.feeds.test/1", SUMMARY_70_WORDS),
        row(2, ""),
        row(3, "ftp://a.feeds.test/3"),
        [None] * 11,
        row(4, "https://A.feeds.test/1", "later row wins"),
        row(5, "https://a.feeds.test/5"),
    ], header_at=4))
    assert parsed["header_row"] == 4 and parsed["count"] == 2
    assert parsed["duplicate_rows"] == 1
    by_url = {r["url"].lower(): r for r in parsed["rows"]}
    assert by_url["https://a.feeds.test/1"]["summary"] == "later row wins"
    text = " | ".join(parsed["warnings"])
    assert "no URL" in text and "is not http(s)" in text and "duplicate of row" in text
    assert "words (target 60-100)" in text

    with pytest.raises(UploadError, match="no usable data rows"):
        parse_reviewed_workbook(book([row(1, "")]))
    with pytest.raises(UploadError, match="No header row found"):
        wb = Workbook()
        wb.active.append(["something", "else"])
        buf = io.BytesIO()
        wb.save(buf)
        parse_reviewed_workbook(buf.getvalue())


def test_the_upload_parser_and_the_exporter_share_one_column_contract():
    from app.bulletin_intelligence.excel_export import HEADERS
    from app.bulletin_intelligence.reviewed_upload import EXPECTED_HEADERS

    assert list(HEADERS) == EXPECTED_HEADERS == [
        "#", "Category", "Date", "Relationship", "Title", "Summary", "Source",
        "Subscription Required", "Relevance", "URL", "Provider"]


# ── Regenerate ───────────────────────────────────────────────────────────────
@needs_open_routes
def test_regenerate_reprocesses_the_existing_articles_and_collects_nothing(
        client, reviewed, monkeypatch):
    engine, arts = reviewed
    monkeypatch.setattr(engine, "ANTHROPIC_KEY", "")
    recorder = install_mock_transport(monkeypatch, lambda r: httpx.Response(500))
    ids_before = set(engine._articles)

    r = client.post(f"{B}/regenerate/fcc_r", json={"force": True})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "started" and body["briefing_id"] == "fcc_r"
    assert body["article_count"] == 3 and body["force"] is True
    assert body["job_id"].startswith("regen_fcc_r_")
    assert set(engine._articles) == ids_before
    assert recorder.requests == []


@needs_open_routes
def test_regenerate_unknown_briefing_is_404(client, bulletin_state):
    assert client.post(f"{B}/regenerate/does-not-exist", json={}).status_code == 404


# ── Purge ────────────────────────────────────────────────────────────────────
@needs_open_routes
def test_purge_needs_its_confirmation_token(client, reviewed):
    engine, arts = reviewed
    for params in ({}, {"confirm": "yes"}, {"confirm": "purge_archive"}):
        r = client.post(f"{B}/admin/purge-articles", params=params)
        assert r.status_code == 400
    assert len(engine._articles) == 3


@needs_open_routes
def test_purge_clears_articles_and_keeps_briefings(client, reviewed):
    engine, arts = reviewed
    engine._articles["synth_other_synth_9"] = make_article(engine, 9, agency_id="synth_other")
    html_before = engine._briefings["fcc_r"].html_content

    r = client.post(f"{B}/admin/purge-articles", params={"confirm": "PURGE_ARCHIVE"})
    assert r.status_code == 200
    assert r.json() == {"status": "purged", "memory_cleared": 4, "durable_deleted": 0}
    # OBSERVATION B-3: the purge is not scoped to an agency. Every agency's
    # articles go. Pinned so that a change to scope it is a deliberate one.
    assert engine._articles == {}
    assert engine._briefings["fcc_r"].html_content == html_before
    assert client.get(f"{B}/briefings/fcc_r/preview").status_code == 200

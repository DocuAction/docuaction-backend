"""FCC Bulletin: article intake, feed deduplication, error recovery, and what a
new intake cycle may and may not change in the archive.

No network and no database. Feeds are synthetic documents behind a mock
transport; the whole-cycle tests replace every collector with a synthetic one
and run the real `run_daily_cycle` over them.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from bulletin_regression_support_2026_12_06 import (  # noqa: F401  (fixtures)
    FIXED_WINDOW_END, FIXED_WINDOW_START, atom_doc, atom_entry, bulletin_state,
    cycle, install_mock_transport, make_article, make_briefing, rss_doc,
    rss_item, xml_response)

pytestmark = pytest.mark.usefixtures("no_outbound_network")

IN_WINDOW = "Fri, 04 Dec 2026 15:00:00 GMT"
FEED_A = "https://a.feeds.test/rss.xml"
FEED_B = "https://b.feeds.test/rss.xml"
FEED_C = "https://c.feeds.test/rss.xml"


@pytest.fixture
def rss_engine(bulletin_state, monkeypatch):
    engine = bulletin_state
    monkeypatch.setattr(engine, "get_briefing_window",
                        lambda: (FIXED_WINDOW_START, FIXED_WINDOW_END))
    monkeypatch.setattr(engine, "MAJOR_OUTLET_FEEDS", [])
    monkeypatch.setattr(engine, "FCC_RSS_FEEDS", {})
    return engine


def _serve(monkeypatch, bodies):
    def handler(request: httpx.Request) -> httpx.Response:
        body = bodies.get(str(request.url))
        if callable(body):
            body = body(request)
        if body is None:
            return httpx.Response(404)
        if isinstance(body, Exception):
            raise body
        if isinstance(body, httpx.Response):
            return body
        return xml_response(body)
    return install_mock_transport(monkeypatch, handler)


def _feeds(engine, monkeypatch, *urls):
    monkeypatch.setattr(engine, "FCC_RSS_FEEDS",
                        {"spectrum_policy": [(u, f"Outlet {i}") for i, u in enumerate(urls)]})


async def _ingest(engine):
    return await engine.ingest_rss(engine.get_agency("fcc"))


# ── Article intake: required fields ──────────────────────────────────────────
async def test_items_missing_a_title_or_link_are_not_taken_in(rss_engine, monkeypatch):
    _feeds(rss_engine, monkeypatch, FEED_A)
    _serve(monkeypatch, {FEED_A: rss_doc(
        rss_item("", "https://a.feeds.test/no-title", IN_WINDOW, "FCC"),
        rss_item("FCC no link", "", IN_WINDOW, "FCC"),
        rss_item("   ", "https://a.feeds.test/blank-title", IN_WINDOW, "FCC"),
        rss_item("FCC complete item", "https://a.feeds.test/ok", IN_WINDOW, "FCC"))})
    out = await _ingest(rss_engine)
    assert [a.title for a in out] == ["FCC complete item"]


async def test_atom_entries_missing_a_title_or_link_are_not_taken_in(rss_engine, monkeypatch):
    _feeds(rss_engine, monkeypatch, FEED_A)
    _serve(monkeypatch, {FEED_A: atom_doc(
        atom_entry("FCC atom no link", "", "2026-12-04T15:00:00Z", "FCC"),
        atom_entry("", "https://a.feeds.test/atom-no-title", "2026-12-04T15:00:00Z", "FCC"),
        atom_entry("FCC atom complete", "https://a.feeds.test/atom-ok",
                   "2026-12-04T15:00:00Z", "FCC"))})
    out = await _ingest(rss_engine)
    assert [(a.title, a.url) for a in out] == [
        ("FCC atom complete", "https://a.feeds.test/atom-ok")]


async def test_every_taken_in_article_carries_the_required_fields(rss_engine, monkeypatch):
    _feeds(rss_engine, monkeypatch, FEED_A)
    _serve(monkeypatch, {FEED_A: rss_doc(
        rss_item("  FCC padded title  ", "  https://a.feeds.test/padded  ", IN_WINDOW,
                 "  FCC padded description  "))})
    (art,) = await _ingest(rss_engine)
    assert art.title == "FCC padded title" and art.url == "https://a.feeds.test/padded"
    assert art.summary == "FCC padded description" == art.full_text
    for field in ("article_id", "agency_id", "source", "source_type", "published_at",
                  "outlet", "topic", "ingested_at", "dedup_hash"):
        assert getattr(art, field), f"{field} must be populated at intake"
    assert datetime.fromisoformat(art.ingested_at).tzinfo is not None


async def test_description_is_capped_at_400_characters(rss_engine, monkeypatch):
    _feeds(rss_engine, monkeypatch, FEED_A)
    _serve(monkeypatch, {FEED_A: rss_doc(
        rss_item("FCC long description", "https://a.feeds.test/long", IN_WINDOW, "F" * 900))})
    (art,) = await _ingest(rss_engine)
    assert len(art.summary) == 400


async def test_at_most_25_items_are_taken_from_one_feed(rss_engine, monkeypatch):
    _feeds(rss_engine, monkeypatch, FEED_A)
    _serve(monkeypatch, {FEED_A: rss_doc(*[
        rss_item(f"FCC item number {i:02d}", f"https://a.feeds.test/{i}", IN_WINDOW, "FCC")
        for i in range(40)])})
    out = await _ingest(rss_engine)
    assert [a.title for a in out] == [f"FCC item number {i:02d}" for i in range(25)]


async def test_client_excluded_domain_never_enters(rss_engine, monkeypatch):
    _feeds(rss_engine, monkeypatch, FEED_A)
    _serve(monkeypatch, {FEED_A: rss_doc(
        rss_item("FCC story on an excluded outlet", "https://www.techdirt.com/2026/fcc",
                 IN_WINDOW, "FCC"),
        rss_item("FCC story elsewhere", "https://a.feeds.test/kept", IN_WINDOW, "FCC"))})
    out = await _ingest(rss_engine)
    assert [a.url for a in out] == ["https://a.feeds.test/kept"]


async def test_broad_outlet_feeds_keep_only_fcc_stories_and_carry_the_paywall_flag(
        rss_engine, monkeypatch):
    monkeypatch.setattr(rss_engine, "MAJOR_OUTLET_FEEDS", [(FEED_A, "Synthetic Daily", True)])
    _serve(monkeypatch, {FEED_A: rss_doc(
        rss_item("Local team wins the cup", "https://a.feeds.test/sport", IN_WINDOW,
                 "Nothing to do with regulators."),
        rss_item("FCC fines synthetic carrier", "https://a.feeds.test/fcc", IN_WINDOW,
                 "The Federal Communications Commission acted."))})
    (art,) = await _ingest(rss_engine)
    assert art.title == "FCC fines synthetic carrier"
    assert art.is_paywalled is True and art.outlet == "Synthetic Daily"
    assert art.topic == "other"


# ── Article intake: dates ────────────────────────────────────────────────────
@pytest.mark.parametrize("raw,expected", [
    ("Fri, 04 Dec 2026 15:00:00 GMT", "2026-12-04T15:00:00+00:00"),       # RFC 2822
    ("Fri, 04 Dec 2026 10:00:00 -0500", "2026-12-04T10:00:00-05:00"),     # offset kept
    ("2026-12-04T15:00:00Z", "2026-12-04T15:00:00+00:00"),                 # Atom / ISO
    ("2026-12-04T15:00:00", "2026-12-04T15:00:00+00:00"),                  # naive -> UTC
    ("2026-12-04", "2026-12-04T00:00:00+00:00"),                           # date only
    ("20261204T150000Z", "2026-12-04T15:00:00+00:00"),                     # GDELT
    ("1796396400", "2026-12-04T15:00:00+00:00"),                           # epoch seconds
])
def test_publish_dates_parse_to_aware_datetimes(raw, expected):
    from app.bulletin_intelligence.engine import _parse_pub_dt

    parsed = _parse_pub_dt(raw)
    assert parsed is not None and parsed.tzinfo is not None
    assert parsed.isoformat() == expected


@pytest.mark.parametrize("raw", ["", "   ", "yesterday", "12/04/2026 maybe", "42", None])
def test_unparseable_publish_dates_are_none_never_now(raw):
    from app.bulletin_intelligence.engine import _parse_pub_dt

    assert _parse_pub_dt(raw) is None


async def test_undated_unparseable_and_stale_items_are_not_taken_in(rss_engine, monkeypatch):
    _feeds(rss_engine, monkeypatch, FEED_A)
    _serve(monkeypatch, {FEED_A: rss_doc(
        rss_item("FCC item with no date", "https://a.feeds.test/nodate", "", "FCC"),
        rss_item("FCC item with a bad date", "https://a.feeds.test/baddate", "soon", "FCC"),
        rss_item("FCC item from last week", "https://a.feeds.test/stale",
                 "Fri, 27 Nov 2026 15:00:00 GMT", "FCC"),
        rss_item("FCC item just before the window", "https://a.feeds.test/edge-out",
                 "Fri, 04 Dec 2026 04:59:59 GMT", "FCC"),
        rss_item("FCC item at the window start", "https://a.feeds.test/edge-in",
                 "Fri, 04 Dec 2026 05:00:00 GMT", "FCC"))})
    out = await _ingest(rss_engine)
    assert [a.url for a in out] == ["https://a.feeds.test/edge-in"]
    assert out[0].published_at == "2026-12-04T05:00:00+00:00"


def test_briefing_window_is_the_previous_business_day_in_eastern_time(monkeypatch):
    from app.bulletin_intelligence import engine

    class _Clock(datetime):
        fixed = None

        @classmethod
        def now(cls, tz=None):
            return cls.fixed.astimezone(tz) if tz else cls.fixed

    monkeypatch.setattr(engine, "datetime", _Clock)
    cases = {
        # (today in ET)                  -> (window start date, window end date)
        datetime(2026, 12, 8, 9, 0): ("2026-12-07", "2026-12-08"),    # Tuesday
        datetime(2026, 12, 7, 9, 0): ("2026-12-04", "2026-12-07"),    # Monday: Fri-Sun
        datetime(2026, 12, 6, 9, 0): ("2026-12-04", "2026-12-06"),    # Sunday
    }
    for local, (start, end) in cases.items():
        _Clock.fixed = local.replace(tzinfo=engine._ET)
        got_start, got_end = engine.get_briefing_window()
        assert (got_start.date().isoformat(), got_end.date().isoformat()) == (start, end)
        assert got_start.utcoffset() == timedelta(hours=-5)
        assert (got_start.hour, got_start.minute) == (0, 0)


def test_raw_ingester_rows_become_articles_or_nothing():
    from app.bulletin_intelligence.engine import _dict_to_article, _hash

    assert _dict_to_article({"title": "FCC", "url": ""}, "fcc") is None
    assert _dict_to_article({"title": " ", "url": "https://a.feeds.test/x"}, "fcc") is None
    art = _dict_to_article({"title": " FCC row ", "url": " https://a.feeds.test/x ",
                            "published_at": "20261204T150000Z", "outlet": "Synthetic"},
                           "fcc", default_source_type="broadcast")
    assert art.title == "FCC row" and art.url == "https://a.feeds.test/x"
    assert art.summary == "FCC row", "a row with no summary falls back to its title"
    assert art.published_at == "2026-12-04T15:00:00+00:00"
    assert art.source_type == "broadcast" and art.outlet == "Synthetic"
    assert art.article_id == f"fcc_{_hash('https://a.feeds.test/x', 'FCC row')}"


# ── Feed deduplication ───────────────────────────────────────────────────────
async def test_the_same_story_in_two_feeds_is_taken_in_once(rss_engine, monkeypatch):
    _feeds(rss_engine, monkeypatch, FEED_A, FEED_B)
    same = rss_item("FCC shared story", "https://shared.feeds.test/story", IN_WINDOW, "FCC")
    _serve(monkeypatch, {
        FEED_A: rss_doc(same, same, rss_item("FCC only in A", "https://a.feeds.test/a",
                                             IN_WINDOW, "FCC")),
        FEED_B: rss_doc(same, rss_item("FCC only in B", "https://b.feeds.test/b",
                                       IN_WINDOW, "FCC"))})
    out = await _ingest(rss_engine)
    assert sorted(a.title for a in out) == ["FCC only in A", "FCC only in B",
                                            "FCC shared story"]
    assert len({a.article_id for a in out}) == 3


def test_dedup_key_is_stable_and_depends_on_url_and_title():
    from app.bulletin_intelligence.engine import _hash

    assert _hash("https://a.feeds.test/x", "FCC") == _hash("https://a.feeds.test/x", "FCC")
    assert _hash("https://a.feeds.test/x", "FCC") != _hash("https://a.feeds.test/y", "FCC")
    assert _hash("https://a.feeds.test/x", "FCC") != _hash("https://a.feeds.test/x", "FCC 2")
    # A stored article_id embeds this value, so the construction may not drift:
    # MD5 over url immediately followed by title, hex encoded.
    import hashlib

    url, title = "https://news.feeds.test/story-one", "FCC adopts synthetic rules"
    assert _hash(url, title) == hashlib.md5(  # noqa: S324 - dedup key, not security
        f"{url}{title}".encode(), usedforsecurity=False).hexdigest()


def test_deduplicate_keeps_one_copy_per_hash_and_per_headline(bulletin_state):
    engine = bulletin_state
    reuters = make_article(engine, 1, outlet="Reuters", title="FCC votes on synthetic item",
                           url="https://reuters.feeds.test/1", relevance_score=0.6)
    blog = make_article(engine, 2, outlet="Unknown Blog", title="FCC votes on synthetic item",
                        url="https://blog.feeds.test/1", relevance_score=0.6)
    exact_copy = make_article(engine, 3, outlet="Reuters", title=reuters.title,
                              url=reuters.url, relevance_score=0.6)
    other = make_article(engine, 4, title="FCC a different synthetic story",
                         url="https://other.feeds.test/1")

    unique = engine.deduplicate([blog, exact_copy, other, reuters])
    assert len(unique) == 2
    kept = next(a for a in unique if a.title == reuters.title)
    assert kept.outlet == "Reuters", "the higher-authority copy is the one retained"
    assert other in unique
    assert engine.deduplicate([]) == []
    assert engine.deduplicate(unique) == unique, "deduplication is idempotent"


def test_url_dedup_accounts_for_every_article_and_prefers_the_canonical_url():
    from app.bulletin_intelligence.url_dedup import (duplicate_flag, find_duplicates,
                                                      normalize_url)

    arts = [
        {"title": "FCC acts on synthetic matter", "outlet": "Wire A",
         "url": "https://amp.news.feeds.test/story/amp/?utm_source=x"},
        {"title": "FCC acts on synthetic matter", "outlet": "Wire A",
         "url": "https://www.news.feeds.test/story"},
        {"title": "Unrelated synthetic headline about spectrum", "outlet": "Wire B",
         "url": "https://b.feeds.test/articles/123456"},
        {"title": "A third entirely different piece on robocalls", "outlet": "Wire C",
         "url": "https://c.feeds.test/articles/123456?utm_campaign=y"},
        {"title": "Query string story one", "outlet": "Wire D",
         "url": "https://d.feeds.test/view?story=1"},
        {"title": "Completely separate topic two", "outlet": "Wire E",
         "url": "https://d.feeds.test/view?story=2"},
    ]
    keepers, groups = find_duplicates(arts)

    accounted = keepers + [d for g in groups for d in g.duplicates]
    assert sorted(a["url"] for a in accounted) == sorted(a["url"] for a in arts)
    assert len(accounted) == len(arts), "nothing is dropped and nothing is counted twice"
    assert arts[1] in keepers and arts[0] not in keepers, "canonical beats AMP"
    assert duplicate_flag(arts[0], groups) == "AMP"
    assert arts[2] in keepers and arts[3] not in keepers, "same publisher article id"
    assert duplicate_flag(arts[3], groups) == "Yes"
    assert arts[4] in keepers and arts[5] in keepers, "?story=1 and ?story=2 differ"
    assert duplicate_flag(arts[4], groups) == "No"
    assert normalize_url("https://WWW.News.feeds.test/story/?utm_medium=z#top") == \
        normalize_url("http://news.feeds.test/story")
    assert find_duplicates([]) == ([], [])
    assert find_duplicates(None) == ([], [])


def test_google_news_dedup_first_occurrence_wins():
    from app.bulletin_intelligence.google_news_collector import deduplicate_by_url

    items = [
        {"title": "FCC story - Wire A", "url": "https://a.feeds.test/1"},
        {"title": "Different headline", "url": "https://a.feeds.test/1"},
        {"title": "FCC story - Wire B", "url": "https://b.feeds.test/1"},
        {"title": "No URL", "url": ""},
        {"title": "FCC other story", "url": "https://c.feeds.test/1"},
    ]
    assert [i["url"] for i in deduplicate_by_url(items)] == [
        "https://a.feeds.test/1", "https://c.feeds.test/1"]


# ── Error recovery inside one collector ──────────────────────────────────────
@pytest.mark.parametrize("failure", [
    httpx.Response(500), httpx.Response(404), httpx.Response(403),
    httpx.Response(200, text=""),
    httpx.ConnectError("synthetic refused"),
    httpx.ReadTimeout("synthetic timeout"),
    RuntimeError("synthetic unexpected error"),
], ids=["http500", "http404", "http403", "empty200", "connect_error", "timeout",
        "unexpected"])
async def test_one_failing_feed_does_not_stop_the_others(failure, rss_engine, monkeypatch):
    _feeds(rss_engine, monkeypatch, FEED_A, FEED_B, FEED_C)
    recorder = _serve(monkeypatch, {
        FEED_A: rss_doc(rss_item("FCC from A", "https://a.feeds.test/1", IN_WINDOW, "FCC")),
        FEED_B: failure,
        FEED_C: rss_doc(rss_item("FCC from C", "https://c.feeds.test/1", IN_WINDOW, "FCC"))})
    out = await _ingest(rss_engine)
    assert sorted(a.title for a in out) == ["FCC from A", "FCC from C"]
    assert recorder.count("b.feeds.test") == 1, "an ordinary feed is tried once, not retried"


async def test_every_feed_failing_returns_an_empty_list_not_an_error(rss_engine, monkeypatch):
    _feeds(rss_engine, monkeypatch, FEED_A, FEED_B)
    _serve(monkeypatch, {FEED_A: httpx.Response(503), FEED_B: httpx.ConnectError("down")})
    assert await _ingest(rss_engine) == []


async def test_fcc_gov_feed_is_retried_once_with_a_browser_user_agent(rss_engine, monkeypatch):
    feed = "https://www.fcc.gov/synthetic/rss.xml"
    _feeds(rss_engine, monkeypatch, feed)
    seen_agents = []

    def fcc(request: httpx.Request):
        seen_agents.append(request.headers.get("user-agent", ""))
        if len(seen_agents) == 1:
            return httpx.Response(403)
        return xml_response(rss_doc(rss_item(
            "FCC retried item", "https://www.fcc.gov/document/synthetic", IN_WINDOW, "FCC")))

    recorder = _serve(monkeypatch, {feed: fcc})
    out = await _ingest(rss_engine)
    assert [a.title for a in out] == ["FCC retried item"]
    assert recorder.count("fcc.gov") == 2
    assert seen_agents[0] != seen_agents[1], "the retry presents a different user agent"
    assert "DocuAction" in seen_agents[0]


async def test_fcc_gov_feed_gives_up_after_two_attempts(rss_engine, monkeypatch):
    feed = "https://www.fcc.gov/synthetic/rss.xml"
    _feeds(rss_engine, monkeypatch, feed, FEED_A)
    recorder = _serve(monkeypatch, {
        feed: httpx.Response(403),
        FEED_A: rss_doc(rss_item("FCC from A", "https://a.feeds.test/1", IN_WINDOW, "FCC"))})
    out = await _ingest(rss_engine)
    assert [a.title for a in out] == ["FCC from A"]
    assert recorder.count("fcc.gov") == 2


async def test_a_deactivated_feed_is_not_requested(rss_engine, monkeypatch):
    from app.bulletin_intelligence.dead_feeds import DEACTIVATED_FEED_URLS, is_deactivated

    dead = next(iter(DEACTIVATED_FEED_URLS))
    assert is_deactivated(dead) and not is_deactivated(FEED_A)
    _feeds(rss_engine, monkeypatch, dead, FEED_A)
    recorder = _serve(monkeypatch, {
        FEED_A: rss_doc(rss_item("FCC from A", "https://a.feeds.test/1", IN_WINDOW, "FCC"))})
    out = await _ingest(rss_engine)
    assert [a.title for a in out] == ["FCC from A"]
    assert recorder.urls == [FEED_A]


# ── Error recovery across a whole cycle ──────────────────────────────────────
def _recent(engine, n, **kw):
    when = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    return make_article(engine, n, published_at=when, **kw)


async def test_a_failing_source_does_not_stop_the_cycle(cycle):
    engine = cycle.engine
    cycle.sources = {
        "rss": [_recent(engine, 1), _recent(engine, 2)],
        "gdelt": RuntimeError("synthetic GDELT outage"),
        "primary": httpx.ConnectError("synthetic fcc.gov outage"),
        "tv": [_recent(engine, 3, source_type="broadcast")],
        "social": TimeoutError("synthetic social timeout"),
    }
    result = await cycle.run()

    assert "error" not in result
    assert result["status"] == "delivered"
    assert result["ingested"] == 3, "partial results from the healthy sources are kept"
    assert result["in_briefing"] >= 1
    assert {"rss", "gdelt", "primary", "tv"} <= set(cycle.calls)
    assert result["briefing_id"] in engine._briefings
    assert {a.article_id for a in engine._articles.values()} == {
        "fcc_synth_1", "fcc_synth_2", "fcc_synth_3"}
    assert "fcc" not in engine._running_cycles, "the cycle lock is released"
    # The only requests a cycle makes itself are the quality gate's link checks.
    assert 1 <= len(cycle.http.requests) <= 5
    assert {r.method for r in cycle.http.requests} == {"HEAD"}
    assert {r.url.host for r in cycle.http.requests} == {"news.feeds.test"}


async def test_a_cycle_with_no_articles_completes_and_stores_nothing(cycle):
    engine = cycle.engine
    cycle.sources = {"rss": RuntimeError("everything is down")}
    result = await cycle.run()
    assert result["ingested"] == 0 and result["in_briefing"] == 0
    assert engine._articles == {}
    assert "fcc" not in engine._running_cycles


async def test_an_overlapping_cycle_is_refused_and_collects_nothing(cycle):
    engine = cycle.engine
    engine._running_cycles["fcc"] = datetime.now(timezone.utc).timestamp()
    result = await cycle.run()
    assert result["status"] == "already_running"
    assert cycle.calls == [] and engine._briefings == {}


async def test_a_stale_cycle_lock_does_not_block_the_next_run(cycle):
    engine = cycle.engine
    engine._running_cycles["fcc"] = (datetime.now(timezone.utc).timestamp()
                                     - engine.CYCLE_LOCK_TTL - 5)
    cycle.sources = {"rss": [_recent(engine, 1)]}
    result = await cycle.run()
    assert result["status"] == "delivered" and result["ingested"] == 1


async def test_an_unregistered_agency_is_an_error_and_collects_nothing(cycle):
    result = await cycle.run("not-registered")
    assert "not registered" in result["error"]
    assert cycle.calls == []


async def test_stale_and_future_dated_articles_are_stopped_by_the_cycle(cycle):
    engine = cycle.engine
    now = datetime.now(timezone.utc)
    cycle.sources = {"rss": [
        _recent(engine, 1),
        make_article(engine, 2, published_at=(now - timedelta(days=90)).isoformat()),
        make_article(engine, 3, published_at=(now + timedelta(days=2)).isoformat()),
    ]}
    result = await cycle.run()
    assert result["ingested"] == 3 and result["after_dedup"] == 1
    assert set(engine._articles) == {"fcc_synth_1"}


# ── Historical article preservation ──────────────────────────────────────────
async def test_a_new_cycle_leaves_earlier_articles_and_briefings_unchanged(cycle):
    engine = cycle.engine
    old_when = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    old_fcc = make_article(engine, 900, published_at=old_when, ingested_at=old_when,
                           summary="Reviewed summary an editor wrote last month.")
    old_other = make_article(engine, 901, agency_id="synth_other", published_at=old_when,
                             ingested_at=old_when)
    old_briefing = make_briefing(engine, "fcc_20261105_000100", [old_fcc],
                                 generated_at=old_when)
    engine._articles.update({old_fcc.article_id: old_fcc, old_other.article_id: old_other})
    engine._briefings[old_briefing.briefing_id] = old_briefing
    before = {aid: asdict(a) for aid, a in engine._articles.items()}
    briefing_before = asdict(old_briefing)

    cycle.sources = {"rss": [_recent(engine, 1), _recent(engine, 2)]}
    result = await cycle.run()

    assert result["status"] == "delivered"
    for aid, snapshot in before.items():
        assert asdict(engine._articles[aid]) == snapshot, f"{aid} was altered by intake"
    assert engine._articles[old_fcc.article_id] is old_fcc
    assert asdict(engine._briefings["fcc_20261105_000100"]) == briefing_before
    assert set(engine._articles) == set(before) | {"fcc_synth_1", "fcc_synth_2"}
    assert set(engine._briefings) == {"fcc_20261105_000100", result["briefing_id"]}
    # The other agency's archive is untouched by an FCC cycle.
    assert [a.article_id for a in engine._articles.values()
            if a.agency_id == "synth_other"] == ["synth_other_synth_901"]


async def test_re_running_the_same_intake_is_idempotent_for_the_archive(cycle):
    engine = cycle.engine

    def same_feed():
        return [_recent(engine, 1), _recent(engine, 2), _recent(engine, 3)]

    cycle.sources = {"rss": same_feed()}
    first = await cycle.run()
    snapshot = {aid: (a.url, a.title, a.agency_id, a.dedup_hash)
                for aid, a in engine._articles.items()}
    first_html = engine._briefings[first["briefing_id"]].html_content

    await asyncio.sleep(1.1)          # briefing ids are minted to the second
    cycle.sources = {"rss": same_feed()}
    second = await cycle.run()

    assert second["briefing_id"] != first["briefing_id"]
    assert {aid: (a.url, a.title, a.agency_id, a.dedup_hash)
            for aid, a in engine._articles.items()} == snapshot, \
        "the same stories must not create new archive rows"
    assert len(engine._articles) == 3
    assert first["ingested"] == second["ingested"] == 3
    assert first["in_briefing"] == second["in_briefing"]
    assert engine._briefings[first["briefing_id"]].html_content == first_html, \
        "an earlier briefing is not rewritten by a later run"
    assert len(engine._briefings) == 2


async def test_archive_search_never_returns_another_agencys_articles(cycle):
    engine = cycle.engine
    engine._articles["synth_other_synth_1"] = make_article(engine, 1, agency_id="synth_other")
    cycle.sources = {"rss": [_recent(engine, 1)]}
    await cycle.run()
    fcc = engine.search_archive("fcc")
    other = engine.search_archive("synth_other")
    assert {a["agency_id"] for a in fcc["articles"]} == {"fcc"}
    assert {a["agency_id"] for a in other["articles"]} == {"synth_other"}
    assert fcc["total"] == 1 and other["total"] == 1


# ── The same-outlet headline rule, and the fixture that tripped it ───────────
# Found 2026-12-06: tests/test_bulletin_store_db_2026_12_06.py failed on about one
# run in five. The synthetic titles ended "(<agency id> <n>)" and the agency id
# was random, so for some ids two different headlines from the same outlet were
# more than 85% similar and the pipeline merged them. These tests pin the rule
# as it is, with the input that reproduced the failure.
_COLLIDING_ID = "a21db_2dd272d137"
_OLD_STYLE = ("FCC fines carrier over unlawful robocall traffic ({a} 1)",
              "FCC chair testifies before Senate commerce panel ({a} 3)")


def _pair(agency_id, outlets=("Synthetic Wire", "Synthetic Wire")):
    return [{"title": t.format(a=agency_id), "outlet": o,
             "url": f"https://news.feeds.test/{agency_id}/story-{i}"}
            for i, (t, o) in enumerate(zip(_OLD_STYLE, outlets))]


def test_same_outlet_headlines_over_85_percent_similar_are_merged():
    from app.bulletin_intelligence import url_dedup

    a, b = _pair(_COLLIDING_ID)
    similarity = url_dedup.jaro_winkler_similarity(
        url_dedup._norm_title(a["title"]), url_dedup._norm_title(b["title"]))
    assert url_dedup.SAME_SOURCE_THRESHOLD < similarity < url_dedup.CROSS_SOURCE_THRESHOLD
    duplicate, reason = url_dedup.is_duplicate(a, b)
    assert duplicate and reason.startswith("same source, headline")
    keepers, groups = url_dedup.find_duplicates([a, b])
    assert keepers == [a] and groups[0].duplicates == [b], "first seen is kept"


def test_the_same_two_headlines_from_different_outlets_are_not_merged():
    from app.bulletin_intelligence import url_dedup

    a, b = _pair(_COLLIDING_ID, outlets=("Synthetic Wire", "Other Wire"))
    assert url_dedup.is_duplicate(a, b) == (False, "")


def test_the_same_two_headlines_without_the_shared_tail_are_not_merged():
    """Same headlines, same outlet, minus the "(<agency id> <n>)" tail: 0.76,
    under the rule. The shared tail is what took the old fixture over it."""
    from app.bulletin_intelligence import url_dedup

    a, b = _pair(_COLLIDING_ID)
    for article in (a, b):
        article["title"] = article["title"].split(" (")[0]
    assert url_dedup.is_duplicate(a, b) == (False, "")


def test_distinct_same_outlet_stories_with_a_shared_frame_are_merged_today():
    """CHARACTERISATION of current behaviour, reported as finding B-5 and not
    changed here. Two different stories from one outlet whose headlines share
    a frame score over 0.85 and the second is left out of the briefing. The
    headlines are invented. If the rule is changed, this test changes with it."""
    from app.bulletin_intelligence import url_dedup

    def story(title, n, outlet="Synthetic Wire"):
        return {"title": title, "outlet": outlet, "url": f"https://news.feeds.test/b5-{n}"}

    first = story("FCC Opens Proceeding on Next Generation 911", 1)
    second = story("FCC Opens Proceeding on Undersea Cable Security", 2)
    assert url_dedup.is_duplicate(first, second)[0] is True
    keepers, _groups = url_dedup.find_duplicates([first, second])
    assert keepers == [first]
    # From different outlets the same pair is kept apart...
    second["outlet"] = "Other Wire"
    assert url_dedup.is_duplicate(first, second)[0] is False
    # ...but a pair that differs by one word is merged whatever the outlet.
    january = story("FCC Chairman Announces Agenda for January Open Meeting", 3)
    february = story("FCC Chairman Announces Agenda for February Open Meeting", 4, "Other Wire")
    assert url_dedup.is_duplicate(january, february)[0] is True


@pytest.mark.parametrize("agency_id", ["fcc", "synth_other", _COLLIDING_ID,
                                       "a21db_1c17149d43", "a21db_4d8dbc7425",
                                       "a21db_ffffffffff"])
def test_the_ten_synthetic_articles_are_never_merged_whatever_the_agency_id(
        bulletin_state, agency_id):
    from app.bulletin_intelligence import url_dedup

    articles = [make_article(bulletin_state, n, agency_id=agency_id) for n in range(10)]
    assert all(agency_id not in a.title for a in articles), "nothing random in a title"
    keepers, groups = url_dedup.find_duplicates(articles)
    assert keepers == articles and not any(g.duplicates for g in groups)
    worst = max(url_dedup.jaro_winkler_similarity(url_dedup._norm_title(x.title),
                                                  url_dedup._norm_title(y.title))
                for i, x in enumerate(articles) for y in articles[i + 1:])
    # The closest pair scores 0.843. That is fixed: no part of a title varies.
    assert worst < url_dedup.SAME_SOURCE_THRESHOLD, f"headlines reach the rule: {worst:.3f}"

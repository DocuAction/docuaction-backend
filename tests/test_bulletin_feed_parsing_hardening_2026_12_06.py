"""Hardened XML feed parsing for every FCC Bulletin collector.

Five places in `app/bulletin_intelligence` parse XML fetched from a remote host:

  engine.ingest_rss                       RSS 2.0 and Atom 1.0, 100+ feeds per cycle
  cspan_fcc_ingest.ingest_fcc_gov         fcc.gov RSS
  fcc_qa_verification._parse_google_rss   Google News RSS (QA leg)
  fcc_talkwalker._parse_feed              Talkwalker alert RSS
  google_news_collector.parse_rss         Google News RSS (collector)

All five now use defusedxml with no stdlib fallback. These tests drive each one
through its real entry point with a mock transport, so what is asserted is the
collector's behaviour, not only the parser's.

No network, no database. Synthetic documents only.
"""
from __future__ import annotations

import logging
from dataclasses import asdict

import httpx
import pytest

from bulletin_regression_support_2026_12_06 import (  # noqa: F401  (fixtures)
    ATOM_1_0, ATTACKS, EXTERNAL_DTD_DECLARED_ONLY, FIXED_WINDOW_END,
    FIXED_WINDOW_START, MALFORMED, RSS_2_0, STORIES,
    block_defusedxml, bulletin_state, install_mock_transport, rss_doc, rss_item,
    xml_response)

pytestmark = pytest.mark.usefixtures("no_outbound_network")

GOOD_FEED = "https://good.feeds.test/rss.xml"
BAD_FEED = "https://bad.feeds.test/rss.xml"
GOOD_STORY = rss_doc(rss_item("FCC healthy feed story", "https://good.feeds.test/a",
                              "Fri, 04 Dec 2026 15:00:00 GMT", "FCC item"))


# ── The library itself refuses each attack ───────────────────────────────────
@pytest.mark.parametrize("name,doc,exc_name", ATTACKS, ids=[a[0] for a in ATTACKS])
def test_defusedxml_raises_on_each_attack_document(name, doc, exc_name):
    """The premise every collector test below rests on."""
    import defusedxml
    from defusedxml import ElementTree as ET
    from xml.etree.ElementTree import ParseError

    with pytest.raises((defusedxml.DefusedXmlException, ParseError)) as caught:
        ET.fromstring(doc)
    assert type(caught.value).__name__ == exc_name


def test_an_unused_external_dtd_is_not_retrieved():
    """A DOCTYPE with a SYSTEM id parses, and nothing is fetched for it.

    `no_outbound_network` turns any connection attempt into a failure, so a
    parser that went to get the DTD would fail this test rather than pass it.
    """
    from defusedxml import ElementTree as ET

    root = ET.fromstring(EXTERNAL_DTD_DECLARED_ONLY)
    assert [e.text for e in root.iter("title")] == ["FCC declared DTD only"]


# ── engine.ingest_rss ────────────────────────────────────────────────────────
@pytest.fixture
def rss_engine(bulletin_state, monkeypatch):
    """The engine with a fixed briefing window and no real feed list."""
    engine = bulletin_state
    monkeypatch.setattr(engine, "get_briefing_window",
                        lambda: (FIXED_WINDOW_START, FIXED_WINDOW_END))
    monkeypatch.setattr(engine, "MAJOR_OUTLET_FEEDS", [])
    monkeypatch.setattr(engine, "FCC_RSS_FEEDS", {})
    return engine


def _feeds(engine, monkeypatch, *urls, topic="spectrum_policy"):
    monkeypatch.setattr(engine, "FCC_RSS_FEEDS",
                        {topic: [(u, f"Outlet {i}") for i, u in enumerate(urls)]})


def _serve(monkeypatch, bodies):
    """`bodies` maps a URL to a document, a Response, or an exception to raise."""
    def handler(request: httpx.Request) -> httpx.Response:
        body = bodies.get(str(request.url))
        if body is None:
            return httpx.Response(404)
        if isinstance(body, Exception):
            raise body
        if isinstance(body, httpx.Response):
            return body
        return xml_response(body)
    return install_mock_transport(monkeypatch, handler)


def _comparable(article) -> dict:
    d = asdict(article)
    d.pop("ingested_at")
    return d


async def test_rss_and_atom_normalise_to_the_same_article(rss_engine, monkeypatch):
    engine = rss_engine
    agency = engine.get_agency("fcc")
    _feeds(engine, monkeypatch, GOOD_FEED)

    _serve(monkeypatch, {GOOD_FEED: RSS_2_0})
    from_rss = await engine.ingest_rss(agency)
    _serve(monkeypatch, {GOOD_FEED: ATOM_1_0})
    from_atom = await engine.ingest_rss(agency)

    assert len(from_rss) == len(from_atom) == len(STORIES)
    assert [_comparable(a) for a in from_rss] == [_comparable(a) for a in from_atom]
    for art, story in zip(from_rss, STORIES):
        assert art.title == story["title"]
        assert art.url == story["url"]
        assert art.published_at == story["iso"]          # normalised to ISO-8601 UTC
        assert art.summary == story["summary"]
        assert art.source == "rss" and art.source_type == "news"
        assert art.agency_id == "fcc" and art.outlet == "Outlet 0"
        assert art.topic == "spectrum_policy"
        assert art.dedup_hash == engine._hash(story["url"], story["title"])
        assert art.article_id == f"fcc_rss_{art.dedup_hash}"


@pytest.mark.parametrize("name,doc", MALFORMED, ids=[m[0] for m in MALFORMED])
async def test_malformed_feed_is_rejected_and_the_cycle_continues(
        name, doc, rss_engine, monkeypatch, caplog):
    engine = rss_engine
    _feeds(engine, monkeypatch, BAD_FEED, GOOD_FEED)
    _serve(monkeypatch, {BAD_FEED: doc, GOOD_FEED: GOOD_STORY})

    with caplog.at_level(logging.DEBUG, logger=engine.logger.name):
        out = await engine.ingest_rss(engine.get_agency("fcc"))

    assert [a.title for a in out] == ["FCC healthy feed story"]
    assert any("RSS parse error" in r.getMessage() and BAD_FEED in r.getMessage()
               for r in caplog.records), "the rejected feed must be named in the log"


@pytest.mark.parametrize("name,doc,exc_name", ATTACKS, ids=[a[0] for a in ATTACKS])
async def test_attack_feed_is_a_controlled_failure(
        name, doc, exc_name, rss_engine, monkeypatch, caplog):
    engine = rss_engine
    _feeds(engine, monkeypatch, BAD_FEED, GOOD_FEED)
    recorder = _serve(monkeypatch, {BAD_FEED: doc, GOOD_FEED: GOOD_STORY})

    with caplog.at_level(logging.DEBUG, logger=engine.logger.name):
        out = await engine.ingest_rss(engine.get_agency("fcc"))

    # Nothing from the hostile document, everything from the healthy one.
    assert [a.title for a in out] == ["FCC healthy feed story"]
    assert not any("evil.feeds.test" in a.url for a in out)
    assert not any("lol" in a.title or "root:" in a.title for a in out)
    # The failure is recorded against the feed that caused it.
    assert any("RSS parse error" in r.getMessage() and BAD_FEED in r.getMessage()
               for r in caplog.records)
    # The collector asked only for the two feeds: no DTD, no entity target.
    assert sorted(recorder.urls) == sorted([BAD_FEED, GOOD_FEED])


async def test_missing_defusedxml_skips_rss_without_a_stdlib_fallback(
        rss_engine, monkeypatch, caplog):
    engine = rss_engine
    _feeds(engine, monkeypatch, GOOD_FEED)
    recorder = _serve(monkeypatch, {GOOD_FEED: GOOD_STORY})
    stdlib_calls = block_defusedxml(monkeypatch)

    with caplog.at_level(logging.ERROR, logger=engine.logger.name):
        out = await engine.ingest_rss(engine.get_agency("fcc"))

    assert out == []
    assert stdlib_calls == []
    assert recorder.requests == [], "no feed is fetched when it cannot be parsed safely"
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert any("defusedxml is not installed" in r.getMessage() for r in errors)


# ── cspan_fcc_ingest.ingest_fcc_gov ──────────────────────────────────────────
FCC_GOV_RSS = "https://www.fcc.gov/news-events/rss.xml"


async def test_fcc_gov_rss_parses_to_article_dicts(monkeypatch):
    from app.bulletin_intelligence import cspan_fcc_ingest as cspan

    install_mock_transport(monkeypatch, lambda r: xml_response(RSS_2_0))
    out = await cspan.ingest_fcc_gov()

    assert [(a["title"], a["url"], a["published_at"]) for a in out] == [
        (s["title"], s["url"], s["rss_date"]) for s in STORIES]
    assert {a["source"] for a in out} == {"FCC.gov"}
    assert {a["source_type"] for a in out} == {"regulatory"}
    assert all(a["summary"] for a in out)


@pytest.mark.parametrize("name,doc", MALFORMED, ids=[m[0] for m in MALFORMED])
async def test_fcc_gov_malformed_feed_returns_nothing(name, doc, monkeypatch, caplog):
    from app.bulletin_intelligence import cspan_fcc_ingest as cspan

    install_mock_transport(monkeypatch, lambda r: xml_response(doc))
    with caplog.at_level(logging.ERROR, logger=cspan.logger.name):
        assert await cspan.ingest_fcc_gov() == []
    assert any("FCC.gov ingest error" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("name,doc,exc_name", ATTACKS, ids=[a[0] for a in ATTACKS])
async def test_fcc_gov_attack_feed_is_a_controlled_failure(
        name, doc, exc_name, monkeypatch, caplog):
    from app.bulletin_intelligence import cspan_fcc_ingest as cspan

    recorder = install_mock_transport(monkeypatch, lambda r: xml_response(doc))
    with caplog.at_level(logging.ERROR, logger=cspan.logger.name):
        assert await cspan.ingest_fcc_gov() == []
    assert any("FCC.gov ingest error" in r.getMessage() for r in caplog.records)
    assert recorder.urls == [FCC_GOV_RSS]


async def test_fcc_gov_missing_defusedxml_skips_without_a_stdlib_fallback(
        monkeypatch, caplog):
    from app.bulletin_intelligence import cspan_fcc_ingest as cspan

    install_mock_transport(monkeypatch, lambda r: xml_response(RSS_2_0))
    stdlib_calls = block_defusedxml(monkeypatch)
    with caplog.at_level(logging.ERROR, logger=cspan.logger.name):
        assert await cspan.ingest_fcc_gov() == []
    assert stdlib_calls == []
    assert any(r.levelno >= logging.ERROR and "defusedxml" in r.getMessage()
               for r in caplog.records)


async def test_primary_sources_keep_govinfo_when_fcc_gov_is_hostile(monkeypatch):
    """One failing primary source does not cost the other."""
    from app.bulletin_intelligence import cspan_fcc_ingest as cspan

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.govinfo.gov":
            return httpx.Response(200, json={"results": [{
                "title": "Synthetic FCC oversight hearing",
                "detailsLink": "https://hearings.feeds.test/1",
                "dateIssued": "2026-12-04"}]})
        return xml_response(ATTACKS[0][1])

    install_mock_transport(monkeypatch, handler)
    out = await cspan.ingest_primary_sources()
    assert [a["title"] for a in out] == ["Synthetic FCC oversight hearing"]


# ── The three pure parsers, through their collectors ─────────────────────────
PURE_PARSERS = [
    ("app.bulletin_intelligence.fcc_talkwalker", "_parse_feed", True),
    ("app.bulletin_intelligence.fcc_qa_verification", "_parse_google_rss", True),
    ("app.bulletin_intelligence.google_news_collector", "parse_rss", False),
]
PURE_IDS = ["talkwalker", "qa_google_news", "google_news_collector"]


def _call(module: str, func: str, takes_query: bool, doc: str):
    import importlib

    parse = getattr(importlib.import_module(module), func)
    return parse(doc, "synthetic") if takes_query else parse(doc)


@pytest.mark.parametrize("module,func,takes_query", PURE_PARSERS, ids=PURE_IDS)
def test_pure_parsers_read_rss_2_0(module, func, takes_query):
    items = _call(module, func, takes_query, RSS_2_0)
    assert [(i["title"], i["url"]) for i in items] == [
        (s["title"], s["url"]) for s in STORIES]
    date_key = "published" if func == "parse_rss" else "published_at"
    assert [i[date_key] for i in items] == [s["rss_date"] for s in STORIES]
    source_key = "source" if func == "parse_rss" else "source_name"
    assert {i[source_key] for i in items} == {"Synthetic Wire"}


@pytest.mark.parametrize("module,func,takes_query", PURE_PARSERS, ids=PURE_IDS)
def test_pure_parsers_do_not_read_atom_and_do_not_fail_on_it(module, func, takes_query):
    """Pins a limit, not a wish: these three read `<item>` only.

    Each consumes one known RSS 2.0 endpoint, so Atom is not expected. If a
    provider ever switched format the feed would yield nothing, without an
    error. Changing that should be a decision, so it is pinned here.
    """
    assert _call(module, func, takes_query, ATOM_1_0) == []


@pytest.mark.parametrize("module,func,takes_query", PURE_PARSERS, ids=PURE_IDS)
@pytest.mark.parametrize("name,doc", MALFORMED, ids=[m[0] for m in MALFORMED])
def test_pure_parsers_reject_malformed_xml(module, func, takes_query, name, doc):
    assert _call(module, func, takes_query, doc) == []


@pytest.mark.parametrize("module,func,takes_query", PURE_PARSERS, ids=PURE_IDS)
@pytest.mark.parametrize("name,doc,exc_name", ATTACKS, ids=[a[0] for a in ATTACKS])
def test_pure_parsers_reject_attacks(module, func, takes_query, name, doc, exc_name):
    assert _call(module, func, takes_query, doc) == []


@pytest.mark.parametrize("module,func,takes_query", PURE_PARSERS, ids=PURE_IDS)
def test_pure_parsers_skip_when_defusedxml_is_missing(
        module, func, takes_query, monkeypatch, caplog):
    import importlib

    importlib.import_module(module)
    stdlib_calls = block_defusedxml(monkeypatch)
    with caplog.at_level(logging.ERROR):
        assert _call(module, func, takes_query, RSS_2_0) == []
    assert stdlib_calls == []
    assert any(r.levelno >= logging.ERROR and "defusedxml is not installed" in r.getMessage()
               for r in caplog.records)


async def test_talkwalker_collector_survives_one_hostile_alert_feed(monkeypatch):
    from app.bulletin_intelligence import fcc_talkwalker as tw

    good, bad = "https://alerts.feeds.test/good", "https://alerts.feeds.test/bad"
    monkeypatch.setattr(tw, "_CONFIGURED", [bad, good])
    monkeypatch.setattr(tw, "_within_hours", lambda published, hours: True)
    recorder = install_mock_transport(
        monkeypatch,
        lambda r: xml_response(ATTACKS[0][1] if str(r.url) == bad else RSS_2_0))

    out = await tw.fetch_all()
    assert sorted(a["url"] for a in out) == sorted(s["url"] for s in STORIES)
    assert {a["qa_source"] for a in out} == {"QA-Talkwalker"}
    assert sorted(recorder.urls) == sorted([bad, good])


async def test_talkwalker_unconfigured_makes_no_request(monkeypatch):
    from app.bulletin_intelligence import fcc_talkwalker as tw

    monkeypatch.setattr(tw, "_CONFIGURED", [])
    recorder = install_mock_transport(monkeypatch, lambda r: xml_response(RSS_2_0))
    assert await tw.fetch_all() == []
    assert recorder.requests == []


async def test_qa_google_news_survives_one_hostile_query(monkeypatch):
    from app.bulletin_intelligence import fcc_qa_verification as qa

    monkeypatch.setattr(qa, "_within_hours", lambda published, hours: True)

    def handler(request: httpx.Request) -> httpx.Response:
        return xml_response(ATTACKS[1][1] if "hostile" in str(request.url) else RSS_2_0)

    install_mock_transport(monkeypatch, handler)
    out = await qa.fetch_google_news(queries=["hostile query", "healthy query"])
    urls = {a["url"] for a in out}
    assert urls == {s["url"] for s in STORIES}
    assert not any("evil.feeds.test" in u for u in urls)


async def test_google_news_collector_survives_hostile_and_failing_feeds(monkeypatch):
    from datetime import datetime, timezone

    from app.bulletin_intelligence.google_news_collector import GoogleNewsCollector

    feeds = [{"name": "hostile", "url": "https://gn.feeds.test/hostile"},
             {"name": "down", "url": "https://gn.feeds.test/down"},
             {"name": "error", "url": "https://gn.feeds.test/error"},
             {"name": "healthy", "url": "https://gn.feeds.test/healthy"}]

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/hostile"):
            return xml_response(ATTACKS[0][1])
        if url.endswith("/down"):
            raise httpx.ConnectError("synthetic connection refused", request=request)
        if url.endswith("/error"):
            return httpx.Response(503)
        return xml_response(RSS_2_0)

    install_mock_transport(monkeypatch, handler)
    out = await GoogleNewsCollector(feeds=feeds).collect_raw(
        now=datetime(2026, 12, 4, 18, 0, tzinfo=timezone.utc))
    assert [(a["title"], a["feed"]) for a in out] == [
        (s["title"], "healthy") for s in STORIES]


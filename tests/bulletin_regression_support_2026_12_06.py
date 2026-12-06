"""Shared synthetic fixtures for the FCC Bulletin regression tests (2026-12-06).

Everything here is synthetic. Hosts use the reserved `.test` TLD, no test that
imports this module may reach the Internet, and nothing here talks to a
scheduler, a live feed or a mail provider. HTTP is served by
`httpx.MockTransport`; the engine's in-memory stores are snapshotted and put
back after each test.

Not collected by pytest (the name does not match `test_*.py`).
"""
from __future__ import annotations

import builtins
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

import httpx
import pytest

# ── Synthetic feed documents ─────────────────────────────────────────────────
# The same two stories, once as RSS 2.0 and once as Atom 1.0.

STORY_1 = {
    "title": "FCC adopts synthetic spectrum sharing rules",
    "url": "https://news.feeds.test/story-one",
    "summary": "The Federal Communications Commission voted on a synthetic item.",
    "rss_date": "Fri, 04 Dec 2026 15:00:00 GMT",
    "atom_date": "2026-12-04T15:00:00Z",
    "iso": "2026-12-04T15:00:00+00:00",
}
STORY_2 = {
    "title": "FCC opens synthetic robocall enforcement docket",
    "url": "https://news.feeds.test/story-two",
    "summary": "A second synthetic FCC item used only by the regression tests.",
    "rss_date": "Fri, 04 Dec 2026 16:30:00 GMT",
    "atom_date": "2026-12-04T16:30:00Z",
    "iso": "2026-12-04T16:30:00+00:00",
}
STORIES = (STORY_1, STORY_2)


def rss_item(title: str = "", link: str = "", pub: str = "", desc: str = "",
             source: str = "", source_url: str = "") -> str:
    parts = ["<item>"]
    if title:
        parts.append(f"<title>{title}</title>")
    if link:
        parts.append(f"<link>{link}</link>")
    if pub:
        parts.append(f"<pubDate>{pub}</pubDate>")
    if desc:
        parts.append(f"<description>{desc}</description>")
    if source:
        parts.append(f'<source url="{source_url}">{source}</source>')
    parts.append("</item>")
    return "".join(parts)


def rss_doc(*items: str) -> str:
    return ('<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>'
            "<title>Synthetic feed</title><link>https://news.feeds.test/</link>"
            "<description>Synthetic</description>"
            + "".join(items) + "</channel></rss>")


def atom_entry(title: str = "", link: str = "", published: str = "",
               summary: str = "") -> str:
    parts = ["<entry>"]
    if title:
        parts.append(f"<title>{title}</title>")
    if link:
        parts.append(f'<link href="{link}"/>')
        parts.append(f"<id>{link}</id>")
    if published:
        parts.append(f"<published>{published}</published>")
        parts.append(f"<updated>{published}</updated>")
    if summary:
        parts.append(f"<summary>{summary}</summary>")
    parts.append("</entry>")
    return "".join(parts)


def atom_doc(*entries: str) -> str:
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<feed xmlns="http://www.w3.org/2005/Atom">'
            "<title>Synthetic feed</title><id>urn:synthetic:feed</id>"
            "<updated>2026-12-04T17:00:00Z</updated>"
            + "".join(entries) + "</feed>")


RSS_2_0 = rss_doc(*[
    rss_item(s["title"], s["url"], s["rss_date"], s["summary"],
             source="Synthetic Wire", source_url="https://news.feeds.test")
    for s in STORIES])

ATOM_1_0 = atom_doc(*[
    atom_entry(s["title"], s["url"], s["atom_date"], s["summary"]) for s in STORIES])

# ── Hostile and broken documents ─────────────────────────────────────────────
_ITEM = ("<item><title>{t}</title><link>https://evil.feeds.test/x</link>"
         "<pubDate>Fri, 04 Dec 2026 15:00:00 GMT</pubDate>"
         "<description>FCC</description></item>")

BILLION_LAUGHS = (
    '<?xml version="1.0"?><!DOCTYPE lolz ['
    '<!ENTITY lol "lol">'
    '<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">'
    '<!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">'
    '<!ENTITY lol4 "&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;">'
    "]><rss><channel>" + _ITEM.format(t="FCC &lol4;") + "</channel></rss>")

EXTERNAL_ENTITY = (
    '<?xml version="1.0"?><!DOCTYPE rss ['
    '<!ENTITY xxe SYSTEM "file:///etc/passwd">'
    "]><rss><channel>" + _ITEM.format(t="FCC &xxe;") + "</channel></rss>")

PARAMETER_ENTITY_DTD = (
    '<?xml version="1.0"?><!DOCTYPE rss ['
    '<!ENTITY % ext SYSTEM "http://evil.feeds.test/x.dtd"> %ext;'
    "]><rss><channel>" + _ITEM.format(t="FCC parameter entity") + "</channel></rss>")

# An external DTD whose entity the body then relies on. Nothing is fetched, so
# the reference is undefined and the document is refused.
EXTERNAL_DTD_WITH_REFERENCE = (
    '<?xml version="1.0"?><!DOCTYPE rss SYSTEM "http://evil.feeds.test/x.dtd">'
    "<rss><channel>" + _ITEM.format(t="FCC &fromdtd;") + "</channel></rss>")

# An external DTD that is declared and never used. It parses; the point of the
# test is that the DTD is not retrieved.
EXTERNAL_DTD_DECLARED_ONLY = (
    '<?xml version="1.0"?><!DOCTYPE rss SYSTEM "http://evil.feeds.test/x.dtd">'
    "<rss><channel>" + _ITEM.format(t="FCC declared DTD only") + "</channel></rss>")

#: (name, document, exception class name defusedxml / expat raises for it)
ATTACKS = [
    ("billion_laughs", BILLION_LAUGHS, "EntitiesForbidden"),
    ("external_entity", EXTERNAL_ENTITY, "EntitiesForbidden"),
    ("parameter_entity_external_dtd", PARAMETER_ENTITY_DTD, "EntitiesForbidden"),
    ("external_dtd_entity_reference", EXTERNAL_DTD_WITH_REFERENCE, "ParseError"),
]

MALFORMED = [
    ("truncated", "<rss><channel><item><title>FCC cut off</title>"),
    ("empty", ""),
    ("whitespace", "   \n  "),
    ("not_xml", "this is not xml at all"),
    ("html_block_page", "<!DOCTYPE html><html><head><title>403</title></head>"
                        "<body><p>blocked<br></body></html>"),
    ("mismatched_tags", "<rss><channel><item><title>FCC</link></item></channel></rss>"),
    ("json_body", '{"error": "rate limited"}'),
    ("bad_entity", "<rss><channel><item><title>FCC &nbsp; item</title></item></channel></rss>"),
]


# ── HTTP: every AsyncClient in the process is served by a mock transport ─────
class Recorder:
    """What the code under test asked the network for."""

    def __init__(self) -> None:
        self.requests: List[httpx.Request] = []

    @property
    def urls(self) -> List[str]:
        return [str(r.url) for r in self.requests]

    def count(self, fragment: str) -> int:
        return sum(1 for u in self.urls if fragment in u)


def install_mock_transport(monkeypatch, handler: Callable[[httpx.Request], httpx.Response]
                           ) -> Recorder:
    """Route every `httpx.AsyncClient` built after this call through `handler`.

    The collectors build their own clients, so the patch is on the class the
    modules look up at call time. The synchronous `httpx.Client` used by
    Starlette's TestClient is left alone.
    """
    recorder = Recorder()

    def _recording(request: httpx.Request) -> httpx.Response:
        recorder.requests.append(request)
        return handler(request)

    transport = httpx.MockTransport(_recording)
    real = httpx.AsyncClient

    class _MockedAsyncClient(real):  # type: ignore[misc, valid-type]
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _MockedAsyncClient)
    return recorder


def xml_response(body: str, status: int = 200) -> httpx.Response:
    return httpx.Response(status, text=body,
                          headers={"content-type": "application/rss+xml"})


def block_defusedxml(monkeypatch) -> List[str]:
    """Make `import defusedxml` fail, and make any stdlib XML parse a test failure.

    Returns the list that records stdlib parse attempts; it must stay empty.
    """
    real_import = builtins.__import__

    def _no_defusedxml(name, *args, **kwargs):
        if name.split(".")[0] == "defusedxml":
            raise ImportError("defusedxml unavailable (simulated)")
        return real_import(name, *args, **kwargs)

    stdlib_calls: List[str] = []
    import xml.etree.ElementTree as stdlib_et

    def _forbidden(name):
        def _raise(*args, **kwargs):
            stdlib_calls.append(name)
            raise AssertionError(
                f"stdlib xml.etree.ElementTree.{name} was called: the parser fell "
                "back to the unsafe stdlib implementation")
        return _raise

    for name in ("fromstring", "XML", "parse", "iterparse"):
        monkeypatch.setattr(stdlib_et, name, _forbidden(name))
    monkeypatch.setattr(builtins, "__import__", _no_defusedxml)
    return stdlib_calls


# ── Engine state ─────────────────────────────────────────────────────────────
FIXED_WINDOW_START = datetime(2026, 12, 4, 5, 0, tzinfo=timezone.utc)   # 00:00 ET
FIXED_WINDOW_END = datetime(2026, 12, 5, 5, 0, tzinfo=timezone.utc)


@pytest.fixture
def bulletin_state(monkeypatch):
    """Empty, isolated engine stores for one test; the originals come back after.

    Also registers a second synthetic agency so cross-agency separation can be
    asserted. Nothing is persisted: `bulletin_store._enabled` is forced off
    unless a test turns it on itself.
    """
    from app.bulletin_intelligence import bulletin_store, engine

    saved_articles = dict(engine._articles)
    saved_briefings = dict(engine._briefings)
    saved_agencies = dict(engine._agencies)
    saved_running = dict(engine._running_cycles)
    engine._articles.clear()
    engine._briefings.clear()
    engine._running_cycles.clear()
    monkeypatch.setattr(bulletin_store, "_enabled", False)
    engine.register_agency(engine.AgencyConfig(
        agency_id="synth_other", name="Synthetic Other Agency", short_name="SOA",
        primary_color="#000000", search_queries=["synthetic"], topics=list(engine.FCC_TOPICS),
        distribution_email="nobody@feeds.test", distribution_list=["nobody@feeds.test"],
        include_broadcast=False, include_social=False, include_regulatory=False))
    try:
        yield engine
    finally:
        for store, saved in ((engine._articles, saved_articles),
                             (engine._briefings, saved_briefings),
                             (engine._agencies, saved_agencies),
                             (engine._running_cycles, saved_running)):
            store.clear()
            store.update(saved)


# Headlines must differ by more than a counter: the pipeline's syndication pass
# merges same-outlet headlines that are more than 85% similar (Jaro-Winkler,
# url_dedup.SAME_SOURCE_THRESHOLD).
#
# The title carries NOTHING but the headline. It used to end "(<agency_id> <n>)".
# With a 16-character random agency id that shared tail was a third of every
# title, which lifted the similarity of two different headlines to 0.83-0.86:
# over the threshold for about one random id in five (for example
# "a21db_2dd272d137", where articles 1 and 3 scored 0.86). The pipeline then
# dropped one of three distinct synthetic articles, correctly by its own rule,
# and the database-backed tests failed on those runs only. The rule and the
# reproducing input are pinned in test_bulletin_intake_dedup_recovery_2026_12_06.
_HEADLINES = (
    "opens inquiry into rural broadband mapping accuracy",
    "fines carrier over unlawful robocall traffic",
    "votes to expand unlicensed spectrum in six gigahertz",
    "chair testifies before Senate commerce panel",
    "approves satellite constellation licence modification",
    "proposes emergency alert system overhaul",
    "rejects petition on broadcast ownership limits",
    "launches review of undersea cable landing rules",
    "adopts caller identification authentication deadline",
    "seeks comment on next generation television transition",
)


def make_article(engine, n: int = 1, *, agency_id: str = "fcc", **overrides: Any):
    """A synthetic, FCC-relevant Article that passes the export validity gate."""
    url = overrides.pop("url", f"https://news.feeds.test/{agency_id}/story-{n}")
    # Ten distinct headlines. Past ten they repeat, and a repeat is a duplicate
    # to the pipeline: pass `title=` when a test needs more than ten articles.
    title = overrides.pop("title", f"FCC {_HEADLINES[n % len(_HEADLINES)]}")
    fields: Dict[str, Any] = dict(
        article_id=f"{agency_id}_synth_{n}",
        agency_id=agency_id,
        source="rss",
        source_type="news",
        title=title,
        url=url,
        published_at=datetime.now(timezone.utc).isoformat(),
        summary=f"The FCC considered synthetic item {n}.",
        full_text=f"The FCC considered synthetic item {n}.",
        author="",
        outlet="Synthetic Wire",
        topic="spectrum_policy",
        relevance_score=0.9,
        ingested_at=datetime.now(timezone.utc).isoformat(),
        dedup_hash=engine._hash(url, title),
    )
    fields.update(overrides)
    return engine.Article(**fields)


def make_briefing(engine, briefing_id: str, articles, *, agency_id: str = "fcc",
                  status: str = "delivered", generated_at: Optional[str] = None,
                  docx_b64: str = "", briefing_date: str = "December 4, 2026"):
    """A Briefing whose HTML links to `articles`, as a rendered briefing does."""
    links = "".join(f'<p><a href="{a.url}">{a.title}</a></p>' for a in articles)
    html = ("<html><head><title>Synthetic briefing</title></head><body>"
            f"<h1>{agency_id.upper()} Daily News</h1>{links}</body></html>")
    return engine.Briefing(
        briefing_id=briefing_id, agency_id=agency_id, briefing_date=briefing_date,
        status=status, html_content=html, article_count=len(articles),
        topic_counts={"spectrum_policy": len(articles)},
        generated_at=generated_at or datetime.now(timezone.utc).isoformat(),
        docx_b64=docx_b64)


# ── A whole collection cycle, with every source replaced ─────────────────────
class CycleHarness:
    """Drives `engine.run_daily_cycle` with synthetic sources.

    Each source is a named slot. A slot holds a list of Articles to return, or
    an exception to raise. Unlisted slots return nothing. No LLM key is set, so
    classification and summaries take their documented no-key path; delivery is
    never requested.
    """

    SLOTS = ("rss", "gdelt", "primary", "tv", "reddit", "bluesky", "youtube",
             "broadcast", "social", "regulatory")

    def __init__(self, engine) -> None:
        self.engine = engine
        self.sources: Dict[str, Any] = {}
        self.calls: List[str] = []
        self.http: Optional[Recorder] = None

    def _slot(self, name: str):
        async def _source(*args, **kwargs):
            self.calls.append(name)
            value = self.sources.get(name, [])
            if isinstance(value, Exception):
                raise value
            return list(value)
        return _source

    async def run(self, agency_id: str = "fcc", lookback_hours: int = 24):
        return await self.engine.run_daily_cycle(agency_id, auto_deliver=False,
                                                 lookback_hours=lookback_hours)


@pytest.fixture
def cycle(bulletin_state, monkeypatch, tmp_path):
    from datetime import timedelta

    from app.bulletin_intelligence import (bluesky_ingest, editor_audit,
                                            fcc_qa_verification, youtube_ingest)
    from app.bulletin_intelligence.providers import perigon

    engine = bulletin_state
    harness = CycleHarness(engine)
    for key in ("NEWSAPI_KEY", "TAVILY_KEY", "NEWSAPI_AI_KEY", "ANTHROPIC_KEY",
                "SENDGRID_KEY"):
        monkeypatch.setattr(engine, key, "")
    monkeypatch.setattr(perigon, "PERIGON_ENABLED", False)
    monkeypatch.setattr(engine, "ingest_rss", harness._slot("rss"))
    monkeypatch.setattr(engine, "_ingest_gdelt_doc_articles", harness._slot("gdelt"))
    monkeypatch.setattr(engine, "_ingest_primary_source_articles", harness._slot("primary"))
    monkeypatch.setattr(engine, "_ingest_broadcast_tv_articles", harness._slot("tv"))
    monkeypatch.setattr(engine, "_ingest_reddit_articles", harness._slot("reddit"))
    monkeypatch.setattr(engine, "ingest_broadcast", harness._slot("broadcast"))
    monkeypatch.setattr(engine, "ingest_social", harness._slot("social"))
    monkeypatch.setattr(engine, "ingest_regulatory", harness._slot("regulatory"))
    monkeypatch.setattr(bluesky_ingest, "ingest_bluesky", harness._slot("bluesky"))
    monkeypatch.setattr(youtube_ingest, "ingest_youtube", harness._slot("youtube"))

    async def _no_qa(classified, hours=24):
        return [], {}

    monkeypatch.setattr(fcc_qa_verification, "run_qa_verification", _no_qa)
    monkeypatch.setattr(editor_audit, "AUDIT_DIR", str(tmp_path / "editor-audit"))
    # The quality gate spot-checks up to five article links with HEAD requests.
    # They are answered here, and recorded so a test can see what was asked for.
    harness.http = install_mock_transport(monkeypatch, lambda request: httpx.Response(200))
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(engine, "get_briefing_window",
                        lambda: (now - timedelta(days=4), now + timedelta(days=1)))
    return harness

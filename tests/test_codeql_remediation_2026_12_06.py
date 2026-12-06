"""Focused tests for the 2026-12-06 static-analysis remediation.

1. Bulletin feed intake: a link counts as a Google News redirect only when its
   HOST is news.google.com. Every Google News feed and item link the collector
   uses today must still qualify.
2. PDF engine probe: the availability reason is a fixed sentence; the text of
   the underlying exception is logged, not returned.
"""
import asyncio
import builtins
import logging

import pytest

from app.bulletin_intelligence import engine as be
from app.reports.engine import pdf_engine


# ── 1. Google News host check ────────────────────────────────────────────────

LEGITIMATE = [
    "https://news.google.com/rss/articles/CBMiQWh0dHBzOi8vZXhhbXBsZS5vcmcvc3Rvcnk?oc=5",
    "https://news.google.com/articles/CBMiQWh0dHBz?hl=en-US&gl=US&ceid=US:en",
    "http://news.google.com/rss/articles/abc",
    "HTTPS://NEWS.GOOGLE.COM/rss/articles/abc",
    "https://news.google.com:443/rss/articles/abc",
    "https://news.google.com./rss/articles/abc",
    "  https://news.google.com/rss/articles/abc  ",
]

NOT_GOOGLE_NEWS = [
    "",
    None,
    "https://publisher.example/story",
    "https://publisher.example/news.google.com/story",
    "https://publisher.example/story?ref=news.google.com",
    "https://publisher.example/story#news.google.com",
    "https://news.google.com.publisher.example/story",
    "https://notnews.google.com/story",
    "https://news.google.com@publisher.example/story",
    "ftp://news.google.com/file",
    "news.google.com/rss/articles/abc",
    "http://[not-a-host/news.google.com",
]


@pytest.mark.parametrize("url", LEGITIMATE)
def test_google_news_links_still_qualify(url):
    assert be._is_google_news_url(url) is True


@pytest.mark.parametrize("url", NOT_GOOGLE_NEWS)
def test_other_links_do_not_qualify(url):
    assert be._is_google_news_url(url) is False


def test_every_configured_google_news_feed_still_qualifies():
    """No source the collector reads today is turned away by the host check."""
    import inspect
    import re

    source = inspect.getsource(be)
    feeds = set(re.findall(r"""["'](https?://[^"'\s]*news\.google\.com[^"'\s]*)["']""", source))
    assert feeds, "expected the engine to configure Google News feeds"
    rejected = sorted(u for u in feeds if not be._is_google_news_url(u))
    assert rejected == []


class _Resp:
    def __init__(self, url):
        self.url = url


class _Client:
    def __init__(self, final_url):
        self.final_url = final_url
        self.requested = []

    async def head(self, url, **kwargs):
        self.requested.append(url)
        return _Resp(self.final_url)


def test_google_news_redirect_is_resolved_to_the_publisher():
    client = _Client("https://publisher.example/story")
    link = "https://news.google.com/rss/articles/abc?oc=5"
    assert asyncio.run(be._resolve_google_news_url(client, link)) == "https://publisher.example/story"
    assert client.requested == [link]


def test_unresolved_google_news_link_is_kept_as_is():
    client = _Client("https://news.google.com/rss/articles/abc?oc=5")
    link = "https://news.google.com/rss/articles/abc?oc=5"
    assert asyncio.run(be._resolve_google_news_url(client, link)) == link


@pytest.mark.parametrize("url", [u for u in NOT_GOOGLE_NEWS if u])
def test_no_request_is_made_for_a_link_on_another_host(url):
    client = _Client("https://elsewhere.example/")
    assert asyncio.run(be._resolve_google_news_url(client, url)) == url
    assert client.requested == []


# ── 2. PDF engine probe reason ───────────────────────────────────────────────

_MARKER = "MARKER-7f3a /opt/private/lib/libexample.so.0"


def _probe_with_import_error(monkeypatch, exc):
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "weasyprint":
            raise exc
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    return pdf_engine._probe.__wrapped__()


@pytest.mark.parametrize("exc, expected", [
    (ImportError(_MARKER), "WeasyPrint is not installed."),
    (OSError(_MARKER), "native libraries are missing."),
])
def test_probe_reason_is_fixed_text_and_detail_is_logged(monkeypatch, caplog, exc, expected):
    with caplog.at_level(logging.WARNING, logger=pdf_engine.logger.name):
        available, reason = _probe_with_import_error(monkeypatch, exc)
    assert available is False
    assert expected in reason
    assert "MARKER" not in reason and "/opt/private" not in reason
    assert _MARKER in caplog.text  # operators still get the cause


def test_probe_reasons_do_not_vary_with_the_exception(monkeypatch):
    first = _probe_with_import_error(monkeypatch, OSError("one"))
    second = _probe_with_import_error(monkeypatch, OSError("a different cause"))
    assert first == second


# ── 3. A redirect that ends on a Google interstitial is not a publisher ──────

GOOGLE_INTERSTITIALS = [
    "https://www.google.com/sorry/index?continue=https://news.google.com/rss/articles/abc&q=x",
    "https://consent.google.com/m?continue=https://news.google.com/rss/articles/abc&gl=DE",
    "https://consent.google.com/m?gl=DE",
    "https://www.google.com/sorry/index",
    "https://google.com/sorry/index",
    "https://accounts.google.com/ServiceLogin",
    "https://NEWS.GOOGLE.COM/articles/abc",
]


@pytest.mark.parametrize("final", GOOGLE_INTERSTITIALS)
def test_redirect_ending_on_a_google_page_keeps_the_original_link(final):
    client = _Client(final)
    link = "https://news.google.com/rss/articles/abc?oc=5"
    assert asyncio.run(be._resolve_google_news_url(client, link)) == link


@pytest.mark.parametrize("final", [
    "https://publisher.example/story",
    "https://google.com.publisher.example/story",
    "https://notgoogle.com/story",
    "https://publisher.example/story?utm_source=google.com",
])
def test_redirect_ending_on_a_publisher_is_still_resolved(final):
    client = _Client(final)
    link = "https://news.google.com/rss/articles/abc?oc=5"
    assert asyncio.run(be._resolve_google_news_url(client, link)) == final

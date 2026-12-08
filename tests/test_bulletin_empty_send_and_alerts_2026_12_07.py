"""Bulletin delivery: findings from the review of backend PR #285. No network, no database."""
import asyncio
import types

import pytest

from app.bulletin_intelligence import engine, scheduler, story_repository


def _article(topic):
    return types.SimpleNamespace(topic=topic)


def test_a_render_with_no_story_counts_zero_not_the_candidates():
    candidates = [_article("a"), _article("b")]
    assert engine._visible_counts([], candidates) == (0, {})
    assert engine._visible_counts(None, candidates) == (2, {"a": 1, "b": 1})
    assert engine._visible_counts([("General", [{"_topic": "a"}])], candidates) == (1, {"a": 1})


def test_only_a_failed_render_returns_none_for_sections(monkeypatch):
    async def broken(*args, **kwargs):
        raise ValueError("boom")

    monkeypatch.setattr(engine, "_prepare_briefing_sections", broken)
    monkeypatch.setattr(engine, "_simple_html", lambda *args: "<p></p>")
    assert asyncio.run(engine.build_briefing_outputs(None, [], "2026-12-07"))[2] is None


def test_a_delivery_skipped_as_empty_is_retried_and_alerted(monkeypatch):
    runs, alerts = [], []

    async def cycle(**kwargs):
        runs.append(kwargs)
        return {"in_briefing": 3, "status": "delivered", "delivery": {"status": "skipped_empty"}}

    async def alert(**kwargs):
        alerts.append(kwargs)

    monkeypatch.setattr(engine, "run_daily_cycle", cycle)
    monkeypatch.setattr(engine, "get_agency",
                        lambda agency_id: types.SimpleNamespace(name="A", short_name="A"))
    monkeypatch.setattr(scheduler, "send_alert", alert)
    monkeypatch.setattr(scheduler, "RETRY_BACKOFF_S", 0)
    result = asyncio.run(scheduler._run_cycle_with_retry(
        "x", label="test", auto_deliver=True, lookback_hours=24))
    assert len(runs) == scheduler.MAX_CYCLE_ATTEMPTS and len(alerts) == 1
    assert "error" in result


def test_an_alert_the_provider_refused_is_sent_again(monkeypatch):
    posts = []

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, *args, **kwargs):
            posts.append(1)
            if len(posts) == 1:
                raise RuntimeError("refused")
            return types.SimpleNamespace(raise_for_status=lambda: None)

    monkeypatch.setenv("SENDGRID_API_KEY", "not-a-real-key")
    monkeypatch.setattr(scheduler.httpx, "AsyncClient", Client)
    monkeypatch.setattr(scheduler, "_alerted", set())

    async def three_times():
        for _ in range(3):
            await scheduler.send_alert("s", "b", reason_key="k")

    asyncio.run(three_times())
    assert len(posts) == 2          # refused, accepted, then suppressed


def test_memory_mode_applies_the_cutoff_and_newest_first(monkeypatch):
    rows = {n: {"article_id": n, "agency_id": "a", "ingested_at": f"2026-12-0{n}"} for n in (1, 3, 2)}
    monkeypatch.setattr(story_repository._db, "conn", lambda: None)
    monkeypatch.setattr(story_repository._db, "_mem_articles", rows)
    got = story_repository.get_articles("a", limit=1, since_iso="2026-12-02")
    assert [r["article_id"] for r in got] == [3]
    assert [r["article_id"] for r in story_repository.get_articles("a", since_iso="2026-12-02")] == [3, 2]

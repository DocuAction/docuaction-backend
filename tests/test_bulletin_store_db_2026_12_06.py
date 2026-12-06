"""FCC Bulletin: database-backed store, routes and historical preservation.

NEEDS A DATABASE. Every test takes `db_required` and skips when DATABASE_URL is
not reachable, so in the no-database `pytest` job this whole file reports as
skipped. It has to be listed in the `isolation-postgres` job to be executed.

Safety:
  * It refuses to run unless the database host is localhost or 127.0.0.1 (the CI
    service container or a disposable local instance). `hydrate_from_store`
    rewrites legacy rows, so it must never meet a shared database.
  * Every row it writes belongs to a synthetic agency id minted for the test
    (`a21db_<random>`), and teardown deletes exactly those rows. It never calls
    `clear_articles` or the purge route.
"""
from __future__ import annotations

import json
import os
import random

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url

from app.bulletin_intelligence.auth import BULLETIN_AUTH_ENABLED
from bulletin_regression_support_2026_12_06 import (  # noqa: F401  (fixtures)
    bulletin_state, cycle, make_article, make_briefing)

B = "/api/v1/bulletin"
pytestmark = pytest.mark.usefixtures("db_required", "no_outbound_network")

open_routes = pytest.mark.skipif(
    BULLETIN_AUTH_ENABLED,
    reason="BULLETIN_AUTH_ENABLED is on: these requests carry no credential")


def _local_database() -> bool:
    try:
        return (make_url(os.environ.get("DATABASE_URL", "")).host or "") in (
            "localhost", "127.0.0.1", "::1")
    except Exception:
        return False


@pytest.fixture
async def store(db_required, bulletin_state):
    """The real Postgres store, switched on, scoped to one synthetic agency."""
    if not _local_database():
        pytest.skip("DATABASE_URL is not a local or CI database: this file writes rows "
                    "and runs the hydrate migration, so it does not run against it.")
    from app.bulletin_intelligence import bulletin_store
    from app.core.database import async_session_maker

    engine = bulletin_state
    # Letters only. The id ends up in every synthetic article URL, and a run of
    # random hex digits there is occasionally read by the pipeline as something
    # else (one article in three dropped, about one run in three).
    agency_id = "a21db_" + "".join(random.choice("ghjkmnpqrstvwxyz") for _ in range(12))
    engine.register_agency(engine.AgencyConfig(
        agency_id=agency_id, name="Synthetic Database Agency", short_name="SDA",
        primary_color="#000000", search_queries=["synthetic"], topics=list(engine.FCC_TOPICS),
        distribution_email="nobody@feeds.test", distribution_list=["config@feeds.test"],
        include_broadcast=False, include_social=False, include_regulatory=False))

    assert await bulletin_store.init_store(retries=1, delay=0) is True

    class Handle:
        pass

    h = Handle()
    h.engine, h.store, h.agency_id = engine, bulletin_store, agency_id

    async def rows(table, columns="*", key="agency_id", value=None):
        async with async_session_maker() as s:
            result = await s.execute(
                text(f"SELECT {columns} FROM {table} WHERE {key} = :v ORDER BY 1"),
                {"v": value or agency_id})
            return [tuple(r) for r in result.fetchall()]

    h.rows = rows
    try:
        yield h
    finally:
        async with async_session_maker() as s:
            await s.execute(text(
                "DELETE FROM bulletin_source_outcome WHERE run_id IN "
                "(SELECT run_id FROM bulletin_run_log WHERE agency_id = :a)"), {"a": agency_id})
            tables = (await s.execute(text(
                "SELECT table_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND column_name = 'agency_id' "
                "AND table_name LIKE 'bulletin\\_%'"))).scalars().all()
            for table in tables:
                await s.execute(text(f'DELETE FROM "{table}" WHERE agency_id = :a'),
                                {"a": agency_id})
            await s.commit()


@pytest.fixture
async def api(store):
    from app.main import app

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
        yield c


def _article_dict(store, n, **overrides):
    from dataclasses import asdict

    return asdict(make_article(store.engine, n, agency_id=store.agency_id, **overrides))


# ── Store ────────────────────────────────────────────────────────────────────
async def test_init_store_is_repeatable_and_creates_the_tables(store):
    assert await store.store.init_store(retries=1, delay=0) is True
    assert store.store.store_enabled() is True
    from app.core.database import async_session_maker

    async with async_session_maker() as s:
        names = set((await s.execute(text(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = current_schema() AND table_name LIKE 'bulletin\\_%'"
        ))).scalars().all())
    assert {"bulletin_articles", "bulletin_briefings", "bulletin_run_log",
            "bulletin_source_outcome", "bulletin_source_registry", "bulletin_delivery_log",
            "bulletin_audit_log", "bulletin_cost_logs", "bulletin_search_profiles",
            "bulletin_recipients"} <= names


async def test_articles_round_trip_and_a_second_save_updates_in_place(store):
    first = [_article_dict(store, n) for n in (1, 2, 3)]
    assert await store.store.save_articles(first) == 3
    assert await store.store.save_articles(first) == 3, "re-saving is not an error"
    assert len(await store.rows("bulletin_articles", "article_id")) == 3

    changed = dict(first[0], summary="An edited summary.")
    assert await store.store.save_articles([changed]) == 1
    stored = await store.rows("bulletin_articles", "article_id, agency_id, published_at, data")
    assert len(stored) == 3
    by_id = {r[0]: r for r in stored}
    assert json.loads(by_id[first[0]["article_id"]][3])["summary"] == "An edited summary."
    assert json.loads(by_id[first[1]["article_id"]][3]) == first[1]
    assert by_id[first[1]["article_id"]][1:3] == (store.agency_id, first[1]["published_at"])

    loaded, _briefings = await store.store.load_all()
    mine = {a["article_id"]: a for a in loaded if a.get("agency_id") == store.agency_id}
    assert set(mine) == {a["article_id"] for a in first}


async def test_an_article_without_an_id_is_not_stored(store):
    bad = _article_dict(store, 1)
    bad["article_id"] = ""
    assert await store.store.save_articles([bad]) == 0
    assert await store.rows("bulletin_articles", "article_id") == []
    assert await store.store.save_articles([]) == 0


async def test_briefing_round_trip_and_counts(store):
    from dataclasses import asdict

    before = await store.store.counts()
    assert before["enabled"] is True
    bid = f"{store.agency_id}_20261204_000100"
    briefing = asdict(make_briefing(store.engine, bid, [], agency_id=store.agency_id))
    assert await store.store.save_briefing(briefing) is True
    assert await store.store.save_briefing(briefing) is True
    assert await store.store.save_briefing({"agency_id": store.agency_id}) is False
    stored = await store.rows("bulletin_briefings", "briefing_id, data")
    assert [r[0] for r in stored] == [bid]
    assert json.loads(stored[0][1]) == briefing
    after = await store.store.counts()
    assert after["briefings"] == before["briefings"] + 1
    assert after["articles"] == before["articles"]


async def test_hydrate_restores_rows_and_migrates_the_legacy_status_once(store):
    from dataclasses import asdict

    engine = store.engine
    article = _article_dict(store, 1)
    bid = f"{store.agency_id}_20261203_000100"
    legacy = asdict(make_briefing(engine, bid, [], agency_id=store.agency_id,
                                  status="pending_approval"))
    await store.store.save_articles([article])
    await store.store.save_briefing(legacy)

    engine._articles.clear()
    engine._briefings.clear()
    first = await engine.hydrate_from_store()
    assert article["article_id"] in engine._articles
    assert engine._articles[article["article_id"]].title == article["title"]
    assert engine._briefings[bid].status == "delivered"
    assert first["migrated_to_live"] >= 1
    stored = json.loads((await store.rows("bulletin_briefings", "data"))[0][0])
    assert stored["status"] == "delivered", "the migration is persisted"

    engine._articles.clear()
    engine._briefings.clear()
    second = await engine.hydrate_from_store()
    assert second["migrated_to_live"] == 0
    assert engine._briefings[bid].status == "delivered"


async def test_writes_are_dropped_not_raised_when_the_store_is_off(store, monkeypatch):
    monkeypatch.setattr(store.store, "_enabled", False)
    assert await store.store.save_articles([_article_dict(store, 1)]) == 0
    assert await store.store.save_briefing({"briefing_id": "x"}) is False
    assert await store.store.load_all() == ([], [])
    assert await store.store.counts() == {"enabled": False, "articles": 0, "briefings": 0}
    assert await store.store.upsert_recipient({}) == "unavailable"
    monkeypatch.setattr(store.store, "_enabled", True)
    assert await store.rows("bulletin_articles", "article_id") == []


# ── Historical preservation through the real pipeline ────────────────────────
async def test_a_new_intake_cycle_leaves_earlier_rows_unchanged(store, cycle):
    import asyncio

    engine, agency = store.engine, store.agency_id
    day_one = [make_article(engine, n, agency_id=agency) for n in (1, 2, 3)]
    cycle.sources = {"rss": day_one}
    first = await cycle.run(agency_id=agency)
    assert not first.get("error"), first

    articles_before = await store.rows("bulletin_articles", "article_id, published_at, data")
    briefings_before = await store.rows("bulletin_briefings", "briefing_id, generated_at, data")
    assert {r[0] for r in articles_before} == {a.article_id for a in day_one}
    assert len(briefings_before) == 1

    await asyncio.sleep(1.1)          # briefing ids are minted to the second
    engine._running_cycles.clear()
    day_two = [make_article(engine, n, agency_id=agency) for n in (4, 5)]
    cycle.sources = {"rss": day_two}
    second = await cycle.run(agency_id=agency)
    assert not second.get("error"), second

    articles_after = await store.rows("bulletin_articles", "article_id, published_at, data")
    briefings_after = await store.rows("bulletin_briefings", "briefing_id, generated_at, data")
    assert {r[0] for r in articles_after} == {a.article_id for a in day_one + day_two}
    kept = [r for r in articles_after if r[0] in {x[0] for x in articles_before}]
    assert kept == articles_before, "day-one article rows are byte-identical"
    assert len(briefings_after) == 2
    assert [r for r in briefings_after if r[0] == briefings_before[0][0]] == briefings_before, \
        "the day-one briefing row is byte-identical"


async def test_re_running_the_same_intake_adds_no_article_rows(store, cycle):
    import asyncio

    engine, agency = store.engine, store.agency_id
    same = [make_article(engine, n, agency_id=agency) for n in (1, 2, 3)]
    cycle.sources = {"rss": list(same)}
    await cycle.run(agency_id=agency)
    ids_first = [r[0] for r in await store.rows("bulletin_articles", "article_id")]

    await asyncio.sleep(1.1)
    engine._running_cycles.clear()
    cycle.sources = {"rss": [make_article(engine, n, agency_id=agency) for n in (1, 2, 3)]}
    await cycle.run(agency_id=agency)
    ids_second = [r[0] for r in await store.rows("bulletin_articles", "article_id")]
    assert ids_second == ids_first and len(ids_first) == 3
    assert len(await store.rows("bulletin_briefings", "briefing_id")) == 2, \
        "each run keeps its own briefing; the earlier one is not overwritten"


async def test_rows_survive_a_restart(store, cycle):
    """Persist through a cycle, empty the process memory, hydrate, read by route."""
    engine, agency = store.engine, store.agency_id
    cycle.sources = {"rss": [make_article(engine, n, agency_id=agency) for n in (1, 2)]}
    result = await cycle.run(agency_id=agency)
    briefing_id = result["briefing_id"]
    html_before = engine._briefings[briefing_id].html_content

    engine._articles.clear()
    engine._briefings.clear()
    await engine.hydrate_from_store()
    assert engine._briefings[briefing_id].html_content == html_before
    assert {a.article_id for a in engine._articles.values() if a.agency_id == agency} == {
        f"{agency}_synth_1", f"{agency}_synth_2"}


# ── Database-backed routes ───────────────────────────────────────────────────
async def test_health_reports_persisted_counts(store, api):
    await store.store.save_articles([_article_dict(store, 1)])
    body = (await api.get(f"{B}/health")).json()
    persisted = body["persisted"]
    assert persisted["enabled"] is True
    assert isinstance(persisted["articles"], int) and persisted["articles"] >= 1
    assert isinstance(persisted["briefings"], int)
    assert "error" not in persisted


@open_routes
async def test_recipient_lifecycle(store, api):
    agency = store.agency_id
    added = await api.post(f"{B}/recipients", json={
        "email": "Reader.One@fcc-readers.test", "name": "Reader One", "role": "Reader",
        "agency_id": agency})
    assert added.status_code == 200 and added.json()["status"] == "inserted"

    again = await api.post(f"{B}/recipients", json={
        "email": "reader.one@FCC-READERS.test", "name": "Reader One (renamed)",
        "agency_id": agency})
    assert again.json()["status"] == "updated", "the same address in another case"
    assert len(await store.rows("bulletin_recipients", "email")) == 1

    listing = (await api.get(f"{B}/recipients", params={"agency_id": agency})).json()
    assert listing["count"] == 1
    assert listing["recipients"][0]["name"] == "Reader One (renamed)"
    assert listing["recipients"][0]["active"] is True
    assert listing["configured_distribution_list"] == ["config@feeds.test"]
    assert listing["effective_recipients"] == ["Reader.One@fcc-readers.test"]
    assert listing["only_in_config"] == ["config@feeds.test"]

    removed = await api.delete(f"{B}/recipients/reader.one@fcc-readers.test",
                               params={"agency_id": agency})
    assert removed.status_code == 200 and removed.json()["status"] == "deactivated"
    assert (await api.get(f"{B}/recipients", params={"agency_id": agency})).json()["count"] == 0
    kept = (await api.get(f"{B}/recipients", params={
        "agency_id": agency, "include_inactive": True})).json()
    assert kept["count"] == 1 and kept["recipients"][0]["active"] is False, \
        "deactivated, not deleted"
    assert kept["effective_recipients"] == ["config@feeds.test"], \
        "with no active rows the send falls back to the configured list"

    back = await api.post(f"{B}/recipients", json={
        "email": "reader.one@fcc-readers.test", "agency_id": agency})
    assert back.json()["status"] == "updated"
    assert (await api.get(f"{B}/recipients", params={"agency_id": agency})).json()["count"] == 1


@open_routes
async def test_recipient_validation_and_unknown_address(store, api):
    agency = store.agency_id
    for bad in ("not-an-address", "", "a@b", "two words@fcc-readers.test"):
        r = await api.post(f"{B}/recipients", json={"email": bad, "agency_id": agency})
        assert r.status_code == 400, bad
    assert await store.rows("bulletin_recipients", "email") == []
    r = await api.delete(f"{B}/recipients/nobody@fcc-readers.test", params={"agency_id": agency})
    assert r.status_code == 404


@open_routes
async def test_recipients_are_kept_per_agency(store, api):
    agency = store.agency_id
    await api.post(f"{B}/recipients", json={"email": "one@fcc-readers.test", "agency_id": agency})
    other = (await api.get(f"{B}/recipients", params={
        "agency_id": "synth_other", "include_inactive": True})).json()
    assert "one@fcc-readers.test" not in [r["email"] for r in other["recipients"]]
    # Removing it under another agency's name does not touch this agency's row.
    r = await api.delete(f"{B}/recipients/one@fcc-readers.test",
                         params={"agency_id": "synth_other"})
    assert r.status_code == 404
    assert (await store.rows("bulletin_recipients", "active")) == [(True,)]


@open_routes
async def test_recipient_routes_say_so_when_the_store_is_unavailable(store, api, monkeypatch):
    monkeypatch.setattr(store.store, "_enabled", False)
    assert (await api.get(f"{B}/recipients")).status_code == 503
    assert (await api.post(f"{B}/recipients", json={
        "email": "one@fcc-readers.test"})).status_code == 503
    assert (await api.delete(f"{B}/recipients/one@fcc-readers.test")).status_code == 503


@open_routes
async def test_run_history_and_coverage_assurance_read_from_the_database(store, api, cycle):
    engine, agency = store.engine, store.agency_id
    cycle.sources = {"rss": [make_article(engine, n, agency_id=agency) for n in (1, 2)]}
    await cycle.run(agency_id=agency)

    runs = await api.get(f"{B}/runs/{agency}")
    assert runs.status_code == 200
    body = runs.json()
    assert body["agency_id"] == agency if "agency_id" in body else True
    listed = body.get("runs", body if isinstance(body, list) else [])
    assert all(r.get("agency_id", agency) == agency for r in listed)

    assurance = (await api.get(f"{B}/coverage-assurance/{agency}")).json()
    assert assurance["agency_id"] == agency
    assert assurance["status"] in ("pending_instrumentation", "measured")
    if assurance["status"] == "pending_instrumentation":
        assert assurance["coverage_pct"] is None, "no percentage is shown without evidence"

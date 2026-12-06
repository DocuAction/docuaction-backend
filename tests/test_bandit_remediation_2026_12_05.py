"""Behaviour pins for the 2026-12-05 static-analysis remediation.

Pure tests: no database, no network. Each one pins that a remediated line still
produces exactly what it produced before.
"""

from __future__ import annotations

import builtins
import hashlib
import io
import tokenize
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


# ── grouping key: the digest, and so every existing key, is unchanged ──

def test_name_location_key_is_the_same_sha1_prefix_as_before():
    from app.Tefca import sam_screening as ss

    member = {"classification": " Individual ", "name": "", "last": " Doe", "first": "Jane ",
              "state": "ny", "zip": "12207-1234"}
    raw = "|".join(["Individual", "", "doe", "jane", "NY", "12207"])
    # The literal is the value the pre-change code produced for this input.
    assert ss._stable_key("name_location", [member]) == "name_location:942dab676d14cefe"
    assert ss._stable_key("name_location", [member]) == (
        "name_location:" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16])  # noqa: S324
    assert ss._stable_key("uei", [{"uei": " abc1 "}, {"uei": "ABC0"}]) == "uei:ABC0"


# ── feed parsing: defusedxml only, same parsed output, hostile XML refused ──

RSS = """<?xml version="1.0"?><rss><channel>
<item><title>FCC adopts new spectrum rules - Example Wire</title>
<link>https://news.example/a</link><pubDate>Sat, 05 Dec 2026 10:00:00 GMT</pubDate>
<source url="https://news.example">Example Wire</source><description>d</description></item>
</channel></rss>"""

BOMB = """<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;">]>
<rss><channel><item><title>&b;</title><link>https://news.example/b</link></item></channel></rss>"""

PARSERS = [("app.bulletin_intelligence.fcc_talkwalker", "_parse_feed"),
           ("app.bulletin_intelligence.fcc_qa_verification", "_parse_google_rss"),
           ("app.bulletin_intelligence.google_news_collector", "parse_rss")]


def _one_arg(parse):
    """The parsers take (xml) or (xml, query); call either with just the XML."""
    import inspect

    return parse if len(inspect.signature(parse).parameters) == 1 else (lambda xml: parse(xml, "fcc"))


@pytest.mark.parametrize("module,func", PARSERS)
def test_feed_parsers_still_parse_and_refuse_entity_expansion(module, func):
    pytest.importorskip("defusedxml")
    mod = pytest.importorskip(module)
    parse = _one_arg(getattr(mod, func))
    items = parse(RSS)
    assert len(items) == 1 and "spectrum rules" in str(items[0])
    assert parse(BOMB) == []          # entity declarations are rejected, never expanded
    assert parse("<not xml") == []


@pytest.mark.parametrize("module,func", PARSERS)
def test_feed_parsers_skip_rather_than_fall_back_when_defusedxml_is_absent(module, func, monkeypatch, caplog):
    mod = pytest.importorskip(module)
    real_import = builtins.__import__

    def no_defusedxml(name, *a, **kw):
        if name.split(".")[0] == "defusedxml":
            raise ImportError("defusedxml unavailable (simulated)")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", no_defusedxml)
    with caplog.at_level("ERROR"):
        assert _one_arg(getattr(mod, func))(RSS) == []   # no unsafe stdlib parse of a remote feed
    assert "defusedxml is not installed" in caplog.text  # and the missing dependency is loud, not silent


@pytest.mark.parametrize("rel", [
    "app/bulletin_intelligence/engine.py",
    "app/bulletin_intelligence/cspan_fcc_ingest.py",
    "app/bulletin_intelligence/fcc_qa_verification.py",
    "app/bulletin_intelligence/fcc_talkwalker.py",
    "app/bulletin_intelligence/google_news_collector.py",
])
def test_feed_modules_no_longer_import_the_stdlib_xml_parser(rel):
    source = (REPO / rel).read_text(encoding="utf-8")
    code = " ".join(t.string for t in tokenize.generate_tokens(io.StringIO(source).readline)
                    if t.type == tokenize.NAME or t.type == tokenize.OP)
    assert "xml . etree" not in code
    assert "from defusedxml import ElementTree" in " ".join(source.split())


# ── drill-down export: the reshaped expression builds the identical statement ──

def test_csv_rows_statement_text_is_unchanged():
    vd = pytest.importorskip("app.reports.data.verification_drilldown")
    import asyncio

    captured = {}

    class _Result:
        def all(self):
            return []

    class _Db:
        async def execute(self, stmt, params):
            captured["sql"], captured["params"] = str(stmt), params
            return _Result()

    source = sorted(vd.SOURCES)[0]
    outcome = next(o for o in vd.OUTCOMES if o != "failed")
    asyncio.run(vd.outcome_entities_csv_rows(_Db(), "00000000-0000-0000-0000-000000000001",
                                             source=source, outcome=outcome, sort="npi; DROP TABLE x"))
    sort_col = vd._SORT_COLUMNS[vd.DEFAULT_SORT]      # an unknown sort falls back to the default column
    expected = vd._population_ctes("x") + vd.EVIDENCE_ROWS_CTE_SQL + f""",
    matches AS (
        SELECT DISTINCT eid FROM rows WHERE key = :source AND outcome = :outcome
    ),
    """ + vd._entity_rows_cte() + f"""
    SELECT entity_id, source_record_id, line_number, entity_name, npi,
           source_record_count
    FROM entity_rows
    ORDER BY {sort_col} NULLS LAST, entity_id
    """
    assert captured["sql"] == expected
    assert "DROP" not in captured["sql"]
    assert set(captured["params"]) == {"i", "source", "outcome"}

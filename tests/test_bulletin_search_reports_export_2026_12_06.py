"""FCC Bulletin: archive search and filtering, report generation, export and
download.

Route-level tests against the real application with a synthetic archive in the
engine's in-memory stores. No network, no database. Downloads are opened and
read, not only status-checked: content type, filename, and that an export for
one agency never carries another agency's stories.
"""
from __future__ import annotations

import base64
import io
from datetime import datetime, timedelta, timezone

import pytest

from app.bulletin_intelligence.auth import BULLETIN_AUTH_ENABLED
from bulletin_regression_support_2026_12_06 import (  # noqa: F401  (fixtures)
    bulletin_state, make_article, make_briefing)

pytestmark = [
    pytest.mark.usefixtures("no_outbound_network"),
    pytest.mark.skipif(
        BULLETIN_AUTH_ENABLED,
        reason="BULLETIN_AUTH_ENABLED is on: these requests carry no credential. The "
               "guards are covered in test_bulletin_routes_rbac_2026_12_06.py"),
]

B = "/api/v1/bulletin"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
NOW = datetime.now(timezone.utc)


def _iso(**ago) -> str:
    return (NOW - timedelta(**ago)).isoformat()


@pytest.fixture
def archive(bulletin_state):
    """Six FCC articles and two for another agency, with known attributes."""
    engine = bulletin_state
    rows = [
        make_article(engine, 1, title="FCC opens spectrum auction for mid-band",
                     summary="Bidding rules for the FCC auction were released.",
                     topic="spectrum_policy", relevance_score=0.95,
                     published_at=_iso(hours=3)),
        make_article(engine, 2, title="FCC fines carrier over ROBOCALL traffic",
                     summary="An enforcement action by the FCC.", topic="consumers_advocacy",
                     relevance_score=0.80, published_at=_iso(hours=20)),
        make_article(engine, 3, title="FCC chair on broadcast ownership",
                     summary="Remarks about the spectrum crunch and the FCC.",
                     topic="media_broadcasting", relevance_score=0.55,
                     source_type="broadcast", published_at=_iso(days=3),
                     broadcast_clip_url="https://clips.feeds.test/3"),
        make_article(engine, 4, title="FCC satellite licence modification approved",
                     summary="A space bureau decision by the FCC.",
                     topic="space_communications", relevance_score=0.70,
                     published_at=_iso(days=10)),
        make_article(engine, 5, title="FCC regulatory filing on undersea cables",
                     summary="A Federal Register notice from the FCC.",
                     topic="international_affairs", relevance_score=0.45,
                     source_type="regulatory", published_at=_iso(days=40)),
        make_article(engine, 6, title="FCC item older than the archive window",
                     summary="Older than twelve months, FCC.", topic="spectrum_policy",
                     relevance_score=0.9, published_at=_iso(days=400)),
        make_article(engine, 1, agency_id="synth_other",
                     title="Other agency spectrum story that must not leak",
                     summary="spectrum auction robocall", published_at=_iso(hours=2)),
        make_article(engine, 2, agency_id="synth_other",
                     title="Other agency second story", published_at=_iso(hours=4)),
    ]
    for a in rows:
        engine._articles[a.article_id] = a
    return engine, rows


def _ids(response) -> list:
    assert response.status_code == 200, response.text
    return [a["article_id"] for a in response.json()["articles"]]


# ── Search and filtering ─────────────────────────────────────────────────────
def test_archive_lists_one_agency_newest_first_within_twelve_months(client, archive):
    r = client.get(f"{B}/archive/fcc")
    assert _ids(r) == ["fcc_synth_1", "fcc_synth_2", "fcc_synth_3", "fcc_synth_4",
                       "fcc_synth_5"]
    body = r.json()
    assert (body["agency_id"], body["total"], body["page"], body["page_size"],
            body["total_pages"]) == ("fcc", 5, 1, 50, 1)
    assert {a["agency_id"] for a in body["articles"]} == {"fcc"}


def test_keyword_search_is_case_insensitive_over_title_and_summary(client, archive):
    assert _ids(client.get(f"{B}/archive/fcc", params={"keyword": "robocall"})) == ["fcc_synth_2"]
    assert _ids(client.get(f"{B}/archive/fcc", params={"keyword": "SPECTRUM"})) == [
        "fcc_synth_1", "fcc_synth_3"], "matches the title of 1 and the summary of 3"
    assert _ids(client.get(f"{B}/archive/fcc", params={"keyword": "no such phrase"})) == []
    assert client.get(f"{B}/archive/fcc", params={"keyword": "zzz"}).json()["total_pages"] == 1


def test_keyword_search_does_not_cross_agencies(client, archive):
    other = client.get(f"{B}/archive/synth_other", params={"keyword": "spectrum"})
    assert _ids(other) == ["synth_other_synth_1"]
    fcc = client.get(f"{B}/archive/fcc", params={"keyword": "must not leak"})
    assert _ids(fcc) == []


def test_topic_source_type_and_relevance_filters(client, archive):
    assert _ids(client.get(f"{B}/archive/fcc", params={"topic": "spectrum_policy"})) == [
        "fcc_synth_1"]
    assert _ids(client.get(f"{B}/archive/fcc", params={"source_type": "broadcast"})) == [
        "fcc_synth_3"]
    assert _ids(client.get(f"{B}/archive/fcc", params={"source_type": "regulatory"})) == [
        "fcc_synth_5"]
    assert _ids(client.get(f"{B}/archive/fcc", params={"min_relevance": 0.7})) == [
        "fcc_synth_1", "fcc_synth_2", "fcc_synth_4"]
    assert _ids(client.get(f"{B}/archive/fcc", params={
        "min_relevance": 0.5, "source_type": "news", "keyword": "fcc"})) == [
        "fcc_synth_1", "fcc_synth_2", "fcc_synth_4"]
    assert _ids(client.get(f"{B}/archive/fcc", params={"topic": "not_a_topic"})) == []


def test_date_range_filters(client, archive):
    start = (NOW - timedelta(days=5)).date().isoformat()
    assert _ids(client.get(f"{B}/archive/fcc", params={"start_date": start})) == [
        "fcc_synth_1", "fcc_synth_2", "fcc_synth_3"]
    end = (NOW - timedelta(days=5)).date().isoformat()
    assert _ids(client.get(f"{B}/archive/fcc", params={"end_date": end})) == [
        "fcc_synth_4", "fcc_synth_5"]
    assert _ids(client.get(f"{B}/archive/fcc", params={
        "start_date": (NOW - timedelta(days=15)).date().isoformat(),
        "end_date": (NOW - timedelta(days=5)).date().isoformat()})) == ["fcc_synth_4"]


def test_end_date_stops_at_the_start_of_that_day(client, bulletin_state):
    """Pins current behaviour. OBSERVATION B-5 (2026-12-06): `end_date` is read as
    00:00 UTC of that date, so a story published later on the end date itself is
    left out. A reader who asks for 'up to 1 December' does not get 1 December."""
    engine = bulletin_state
    a = make_article(engine, 1, published_at="2026-12-01T15:00:00+00:00")
    engine._articles[a.article_id] = a
    assert _ids(client.get(f"{B}/archive/fcc", params={"end_date": "2026-12-01"})) == []
    assert _ids(client.get(f"{B}/archive/fcc", params={"end_date": "2026-12-02"})) == [
        "fcc_synth_1"]


def test_an_unreadable_date_filter_is_ignored_not_an_error(client, archive):
    """Pins current behaviour. OBSERVATION B-6: a date the server cannot parse is
    dropped without a message, and the unfiltered list comes back."""
    r = client.get(f"{B}/archive/fcc", params={"start_date": "last tuesday"})
    assert r.status_code == 200
    assert r.json()["total"] == 5, "every row inside twelve months, unfiltered"


def test_pagination(client, archive):
    first = client.get(f"{B}/archive/fcc", params={"page_size": 2})
    assert _ids(first) == ["fcc_synth_1", "fcc_synth_2"]
    assert (first.json()["total"], first.json()["total_pages"]) == (5, 3)
    assert _ids(client.get(f"{B}/archive/fcc", params={"page_size": 2, "page": 3})) == [
        "fcc_synth_5"]
    assert _ids(client.get(f"{B}/archive/fcc", params={"page_size": 2, "page": 9})) == []


@pytest.mark.parametrize("params", [
    {"page": 0}, {"page": -1}, {"page_size": 0}, {"page_size": 201},
    {"min_relevance": 1.5}, {"min_relevance": -0.1}, {"page": "abc"},
])
def test_out_of_range_search_parameters_are_rejected(client, archive, params):
    assert client.get(f"{B}/archive/fcc", params=params).status_code == 422


def test_search_for_an_unknown_agency_is_404(client, archive):
    assert client.get(f"{B}/archive/not-an-agency").status_code == 404
    assert client.get(f"{B}/archive/not-an-agency/stats").status_code == 404


def test_articles_with_unusable_dates_do_not_break_search(client, bulletin_state):
    engine = bulletin_state
    for n, value in enumerate(["", "not a date", "Fri, 04 Dec 2026 15:00:00 GMT"], 1):
        a = make_article(engine, n, published_at=value)
        engine._articles[a.article_id] = a
    odd = make_article(engine, 4)
    odd.published_at = None
    engine._articles[odd.article_id] = odd
    r = client.get(f"{B}/archive/fcc")
    assert r.status_code == 200 and r.json()["total"] == 4
    stats = client.get(f"{B}/archive/fcc/stats")
    assert stats.status_code == 200 and stats.json()["total_articles"] == 4


def test_archive_statistics(client, archive):
    body = client.get(f"{B}/archive/fcc/stats").json()
    assert body["agency_id"] == "fcc" and body["total_articles"] == 6
    assert body["by_topic"]["spectrum_policy"] == 2
    assert body["by_source_type"] == {"news": 4, "broadcast": 1, "regulatory": 1}
    assert sum(body["monthly_volume"].values()) == 6
    assert list(body["monthly_volume"]) == sorted(body["monthly_volume"])
    assert client.get(f"{B}/archive/synth_other/stats").json()["total_articles"] == 2


def test_broadcast_clips_listing(client, archive):
    body = client.get(f"{B}/archive/fcc/clips").json()
    assert [a["article_id"] for a in body["articles"]] == ["fcc_synth_3"]
    assert body["articles"][0]["clip_url"] == "https://clips.feeds.test/3"
    assert client.get(f"{B}/archive/fcc/clips", params={"page_size": 101}).status_code == 422


def test_export_validity_filter():
    """What the download routes will and will not put in a client file."""
    from app.bulletin_intelligence.bulletin_download_routes import _is_valid_article

    class A:
        def __init__(self, **kw):
            self.url = "https://news.feeds.test/a"
            self.title = "FCC adopts rule"
            self.summary = "The FCC acted."
            self.relevance_score, self.topic, self.source_type = 0.8, "spectrum_policy", "news"
            self.__dict__.update(kw)

    assert _is_valid_article(A())
    assert not _is_valid_article(A(url="https://www.techdirt.com/fcc"))
    assert not _is_valid_article(A(url="https://example.com/demo"))
    assert not _is_valid_article(A(title="[DEMO] FCC story"))
    assert not _is_valid_article(A(summary="A demonstration article about the FCC"))
    assert not _is_valid_article(A(source_type="social"))
    assert not _is_valid_article(A(relevance_score=0.39))
    assert not _is_valid_article(A(topic="other", relevance_score=0.59))
    assert not _is_valid_article(A(title="Telecom merger", summary="No agency named",
                                   relevance_score=0.69))
    assert _is_valid_article(A(title="Telecom merger", summary="No agency named",
                               relevance_score=0.7))
    assert _is_valid_article(A(title="Brendan Carr speaks", summary="", relevance_score=0.45))


# ── Briefing reads ───────────────────────────────────────────────────────────
@pytest.fixture
def briefings(archive):
    engine, rows = archive
    fcc_recent = [r for r in rows if r.agency_id == "fcc"][:2]
    other = [r for r in rows if r.agency_id == "synth_other"]
    docx = base64.b64encode(b"PK\x03\x04 synthetic docx bytes").decode()
    engine._briefings.update({
        "fcc_20261203_000100": make_briefing(
            engine, "fcc_20261203_000100", fcc_recent, generated_at=_iso(days=2),
            briefing_date="December 3, 2026"),
        "fcc_20261204_000100": make_briefing(
            engine, "fcc_20261204_000100", fcc_recent, generated_at=_iso(days=1),
            docx_b64=docx, briefing_date="December 4, 2026"),
        "synth_other_20261204_000100": make_briefing(
            engine, "synth_other_20261204_000100", other, agency_id="synth_other",
            generated_at=_iso(hours=1), briefing_date="December 4, 2026"),
    })
    return engine, fcc_recent, other


def test_latest_returns_the_newest_briefing_for_that_agency_without_payloads(
        client, briefings):
    body = client.get(f"{B}/latest/fcc").json()
    assert body["briefing_id"] == "fcc_20261204_000100" and body["agency_id"] == "fcc"
    assert set(body) == {"briefing_id", "agency_id", "briefing_date", "status",
                         "generated_at", "delivered_at", "article_count", "topic_counts",
                         "preview_url"}
    assert body["preview_url"].endswith("/api/v1/bulletin/briefings/fcc_20261204_000100/preview")
    assert client.get(f"{B}/latest/synth_other").json()["briefing_id"] == \
        "synth_other_20261204_000100"
    assert client.get(f"{B}/latest/nobody").status_code == 404


def test_latest_preview_redirects_to_the_newest_briefing(client, briefings):
    r = client.get(f"{B}/latest/fcc/preview", follow_redirects=False)
    assert r.status_code == 307
    assert r.headers["location"] == "/api/v1/bulletin/briefings/fcc_20261204_000100/preview"


def test_history_is_newest_first_per_agency_and_carries_no_document_bodies(
        client, briefings):
    body = client.get(f"{B}/history/fcc").json()
    assert body["count"] == 2
    assert [b["briefing_id"] for b in body["briefings"]] == [
        "fcc_20261204_000100", "fcc_20261203_000100"]
    for b in body["briefings"]:
        assert "html_content" not in b and "docx_b64" not in b
        assert b["agency_id"] == "fcc"
        # The fields the Delivery Dashboard reads.
        assert {"briefing_id", "briefing_date", "article_count", "delivered_at",
                "delivery_recipients"} <= set(b)
    assert client.get(f"{B}/history/nobody").json() == {
        "agency_id": "nobody", "count": 0, "briefings": []}


def test_briefing_detail_omits_the_document_bodies(client, briefings):
    body = client.get(f"{B}/briefings/fcc_20261204_000100").json()
    assert body["briefing_id"] == "fcc_20261204_000100"
    assert "html_content" not in body and "docx_b64" not in body
    assert client.get(f"{B}/briefings/nope").status_code == 404


# ── Report generation ────────────────────────────────────────────────────────
def test_preview_serves_the_stored_html(client, briefings):
    engine, fcc_recent, _other = briefings
    r = client.get(f"{B}/briefings/fcc_20261204_000100/preview")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    for a in fcc_recent:
        assert a.url in r.text and a.title in r.text
    assert "must not leak" not in r.text
    assert client.get(f"{B}/briefings/nope/preview").status_code == 404


def test_email_preview_is_the_modern_body_for_that_briefing(client, briefings):
    engine, fcc_recent, _other = briefings
    r = client.get(f"{B}/email-preview/fcc_20261204_000100")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert "FCC Daily News Summary" in r.text
    assert "December 4, 2026 | 2 Articles" in r.text
    for a in fcc_recent:
        assert a.url in r.text
    assert "must not leak" not in r.text
    assert "<script" not in r.text.lower()
    assert client.get(f"{B}/email-preview/nope").status_code == 404


def test_email_body_escapes_article_text_and_says_when_it_is_empty():
    from app.bulletin_intelligence.email_template import build_email_html, build_subject

    class A:
        title = 'FCC <script>alert("x")</script> ruling'
        summary = "Summary with <b>markup</b> & an ampersand"
        url = "https://news.feeds.test/a?x=1&y=2"
        outlet = "Wire <One>"
        topic = "spectrum_policy"
        relevance_score = 0.9
        is_paywalled = False
        published_at = "2026-12-04T15:00:00+00:00"

    html = build_email_html([A()], briefing_date="December 4, 2026")
    # Feed markup is stripped, and what is left is escaped.
    assert "<script" not in html and "<b>" not in html and "<One>" not in html
    assert "FCC alert(&quot;x&quot;) ruling" in html
    assert "Summary with markup &amp; an ampersand" in html
    assert 'href="https://news.feeds.test/a?x=1&amp;y=2"' in html
    assert "December 4, 2026 | 1 Article<" in html
    assert "Contract 273FCC26F0061" in html
    empty = build_email_html([], briefing_date="December 4, 2026")
    assert "No articles met the criteria for this briefing." in empty
    assert "| 0 Articles" in empty
    assert build_subject("December 4, 2026") == "FCC Daily News Summary – December 4, 2026"


def test_coverage_report_is_rebuilt_from_the_latest_briefing(client, briefings, monkeypatch):
    engine, _fcc, _other = briefings
    monkeypatch.setattr(engine, "_last_coverage", {})
    r = client.get(f"{B}/coverage/fcc")
    assert r.status_code == 200
    body = r.json()
    # The fields the Ops Console and QA Dashboard read.
    assert isinstance(body["in_briefing"], int)
    assert isinstance(body["missing_category_warnings"], list)
    assert "duplicates_removed" in body and "subscription_stories" in body
    assert client.get(f"{B}/coverage/nobody").status_code == 404


def test_executive_pdf_is_generated_from_sections(tmp_path):
    pytest.importorskip("reportlab")
    from app.bulletin_intelligence.pdf_generator import generate_pdf

    class A:
        def __init__(self, n, paywalled=False):
            self.article_id = f"a{n}"
            self.title = f"FCC synthetic story {n} & <more>"
            self.summary = "The FCC acted on a synthetic item."
            self.outlet, self.url = "Synthetic Wire", f"https://news.feeds.test/{n}"
            self.is_paywalled = paywalled
            self.published_at = "2026-12-04T15:00:00+00:00"

    out = tmp_path / "briefing.pdf"
    result = generate_pdf(
        str(out), "Federal Communications Commission", "FCC", "December 4, 2026",
        ["spectrum", "empty"], {"spectrum": "Spectrum Policy", "empty": "Empty Section"},
        {"spectrum": [A(1), A(2, paywalled=True)], "empty": []}, {"a1": [A(3)]})
    assert result == str(out)
    data = out.read_bytes()
    assert data.startswith(b"%PDF-") and data.rstrip().endswith(b"%%EOF")
    assert len(data) > 1500


def test_pdf_download_is_a_pdf_or_an_honest_html_fallback(client, briefings):
    r = client.get(f"{B}/briefings/fcc_20261204_000100/pdf")
    assert r.status_code == 200
    disposition = r.headers["content-disposition"]
    if r.headers["content-type"].startswith("application/pdf"):
        assert r.content.startswith(b"%PDF-")
        assert disposition == "attachment; filename=FCC_Briefing_fcc_20261204_000100.pdf"
    else:
        # No PDF engine on this host: the page is served as HTML and named as HTML.
        assert r.headers["content-type"].startswith("text/html")
        assert disposition == "inline; filename=FCC_Briefing_fcc_20261204_000100.html"
        assert "Synthetic briefing" in r.text
    assert client.get(f"{B}/briefings/nope/pdf").status_code == 404


# ── Export and download ──────────────────────────────────────────────────────
def _workbook(response):
    from openpyxl import load_workbook

    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == XLSX
    assert response.content.startswith(b"PK")
    return load_workbook(io.BytesIO(response.content))


def _sheet_urls(ws) -> set:
    return {c for row in ws.iter_rows(values_only=True) for c in row
            if isinstance(c, str) and c.startswith("http")}


def test_public_briefing_excel(client, briefings):
    from app.bulletin_intelligence.excel_export import HEADERS

    engine, fcc_recent, other = briefings
    r = client.get(f"{B}/briefings/fcc_20261204_000100/excel")
    wb = _workbook(r)
    assert r.headers["content-disposition"] == \
        'attachment; filename="FCC_Bulletin_December_4_2026.xlsx"'
    assert wb.sheetnames == ["FCC Daily Bulletin", "Google News Cross-Check", "Summary"]
    ws = wb["FCC Daily Bulletin"]
    assert [c.value for c in ws[1]] == list(HEADERS)
    assert ws.max_row == 1 + len(fcc_recent)
    assert _sheet_urls(ws) == {a.url for a in fcc_recent}
    everything = " ".join(str(c) for s in wb for row in s.iter_rows(values_only=True)
                          for c in row if c is not None)
    assert "must not leak" not in everything and "synth_other" not in everything
    assert "<" not in " ".join(str(ws.cell(row=r_, column=6).value)
                               for r_ in range(2, ws.max_row + 1))


@pytest.fixture
def signed_in_viewer():
    """The QA workbook always requires a viewer (whatever BULLETIN_AUTH_ENABLED
    says); these export tests are about content, so stand in a signed-in one."""
    from types import SimpleNamespace

    from app.bulletin_intelligence.auth import require_viewer
    from app.main import app

    app.dependency_overrides[require_viewer] = lambda: SimpleNamespace(role="viewer")
    try:
        yield
    finally:
        app.dependency_overrides.pop(require_viewer, None)


def test_qa_briefing_excel_adds_internal_columns_after_the_client_ones(
        client, briefings, signed_in_viewer):
    from app.bulletin_intelligence.excel_export import HEADERS

    r = client.get(f"{B}/briefings/fcc_20261204_000100/excel-qa")
    wb = _workbook(r)
    assert r.headers["content-disposition"] == \
        "attachment; filename=FCC_Briefing_QA_December42026.xlsx"
    header = [c.value for c in wb[wb.sheetnames[0]][1]]
    assert header[:len(HEADERS)] == list(HEADERS), "A-K are identical in both downloads"
    assert len(header) > len(HEADERS)


def test_another_agencys_briefing_exports_only_its_own_articles(client, briefings):
    engine, fcc_recent, other = briefings
    wb = _workbook(client.get(f"{B}/briefings/synth_other_20261204_000100/excel"))
    assert _sheet_urls(wb[wb.sheetnames[0]]) == {a.url for a in other}


def test_a_briefing_that_links_to_another_agencys_story_does_not_export_it(
        client, briefings):
    """The export matches links back to the archive by agency as well as URL."""
    engine, fcc_recent, other = briefings
    engine._briefings["fcc_mixed"] = make_briefing(
        engine, "fcc_mixed", [fcc_recent[0], other[0]])
    wb = _workbook(client.get(f"{B}/briefings/fcc_mixed/excel"))
    assert _sheet_urls(wb[wb.sheetnames[0]]) == {fcc_recent[0].url}


@pytest.mark.parametrize("path", ["excel", "docx", "pdf", "preview"])
def test_downloads_for_an_unknown_briefing_are_404(client, briefings, path):
    assert client.get(f"{B}/briefings/does-not-exist/{path}").status_code == 404


def test_qa_download_for_an_unknown_briefing_is_404_when_signed_in(
        client, briefings, signed_in_viewer):
    assert client.get(f"{B}/briefings/does-not-exist/excel-qa").status_code == 404


def test_qa_download_refuses_an_anonymous_caller_whatever_the_flag(client, briefings):
    assert client.get(f"{B}/briefings/fcc_20261204_000100/excel-qa").status_code == 401


def test_stored_word_document_download(client, briefings):
    r = client.get(f"{B}/briefings/fcc_20261204_000100/docx")
    assert r.status_code == 200 and r.headers["content-type"] == DOCX
    assert r.headers["content-disposition"] == \
        'attachment; filename="FCC_Daily_News_December_4_2026.docx"'
    assert r.content == b"PK\x03\x04 synthetic docx bytes"
    missing = client.get(f"{B}/briefings/fcc_20261203_000100/docx")
    assert missing.status_code == 404 and "No Word document" in missing.text


@pytest.mark.parametrize("method", ["get", "post"])
def test_generated_word_document(client, briefings, method):
    from docx import Document

    engine, fcc_recent, _other = briefings
    r = getattr(client, method)(f"{B}/generate-word/fcc_20261204_000100")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == DOCX
    assert r.headers["content-disposition"] == \
        'attachment; filename="FCC_Bulletin_Dec04_2026.docx"'
    text = "\n".join(p.text for p in Document(io.BytesIO(r.content)).paragraphs)
    for a in fcc_recent:
        assert a.title in text
    assert "must not leak" not in text
    assert getattr(client, method)(f"{B}/generate-word/nope").status_code == 404


def test_word_filename_for_each_date_shape():
    from app.bulletin_intelligence.word_generator import filename_for

    assert filename_for("August 9, 2026") == "FCC_Bulletin_Aug09_2026.docx"
    assert filename_for("2026-08-09") == "FCC_Bulletin_Aug09_2026.docx"
    assert filename_for("not a date") == "FCC_Bulletin_briefing.docx"
    assert filename_for("", "SOA") == "SOA_Bulletin_briefing.docx"


def test_period_download_options_count_only_that_agencys_exportable_articles(
        client, archive):
    body = client.get(f"{B}/download-options/fcc").json()
    assert body["agency_id"] == "fcc" and body["total_articles_in_archive"] == 6
    counts = {o["days"]: o["article_count"] for o in body["options"]}
    assert list(counts) == [1, 2, 3, 4, 5, 7, 14, 30, 60, 90, 180]
    # 1: stories 1 and 2. 3 falls on the boundary of "4 days". 5 (relevance 0.45,
    # FCC named) is exportable from 60 days on. 6 is 400 days old.
    assert (counts[1], counts[4], counts[14], counts[60], counts[180]) == (2, 3, 4, 5, 5)
    opt = body["options"][0]
    assert opt["label"] == "Last 24 Hours"
    assert opt["download_url"] == "/api/v1/bulletin/download/fcc?days=1"
    assert opt["excel_url"] == "/api/v1/bulletin/download-excel/fcc?days=1"
    assert client.get(f"{B}/download-options/nobody").status_code == 404


def test_period_word_download(client, archive):
    from docx import Document

    r = client.get(f"{B}/download/fcc", params={"days": 1})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == DOCX
    disposition = r.headers["content-disposition"]
    assert disposition.startswith("attachment; filename=") and disposition.endswith(".docx")
    doc = Document(io.BytesIO(r.content))
    text = "\n".join(p.text for p in doc.paragraphs)
    assert "FCC opens spectrum auction for mid-band" in text
    assert "FCC fines carrier over ROBOCALL traffic" in text
    assert "satellite licence" not in text, "outside the one-day window"
    assert "must not leak" not in text


def test_period_excel_download(client, archive):
    r = client.get(f"{B}/download-excel/fcc", params={"days": 7})
    wb = _workbook(r)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    assert r.headers["content-disposition"] in (
        f"attachment; filename=FCC_Bulletin_QA_7day_{stamp}.xlsx",
        # the request can straddle midnight UTC
        f"attachment; filename=FCC_Bulletin_QA_7day_"
        f"{(datetime.now(timezone.utc) - timedelta(days=1)).strftime('%Y%m%d')}.xlsx")
    urls = set().union(*[_sheet_urls(s) for s in wb])
    assert urls == {"https://news.feeds.test/fcc/story-1", "https://news.feeds.test/fcc/story-2",
                    "https://news.feeds.test/fcc/story-3"}


@pytest.mark.parametrize("route", ["download", "download-excel"])
def test_period_downloads_validate_their_inputs(client, archive, route):
    assert client.get(f"{B}/{route}/fcc", params={"days": 6}).status_code == 400
    assert client.get(f"{B}/{route}/fcc", params={"days": "x"}).status_code == 422
    assert client.get(f"{B}/{route}/nobody", params={"days": 1}).status_code == 404


def test_period_download_with_nothing_to_export_is_404(client, bulletin_state):
    assert client.get(f"{B}/download/fcc", params={"days": 1}).status_code == 404
    assert client.get(f"{B}/download-excel/fcc", params={"days": 1}).status_code == 404


def test_download_bar_is_added_at_serve_time_only(client, bulletin_state):
    engine = bulletin_state
    anchor = '<div style="border-top:1px solid #4f7fbd;margin:12px auto;max-width:560px"></div>'
    b = make_briefing(engine, "fcc_bar", [make_article(engine, 1)])
    b.html_content = f"<html><body>{anchor}<p>body</p></body></html>"
    engine._briefings["fcc_bar"] = b
    stored = b.html_content

    r = client.get(f"{B}/briefings/fcc_bar/preview")
    assert 'href="/api/v1/bulletin/briefings/fcc_bar/excel"' in r.text
    assert 'href="/api/v1/bulletin/briefings/fcc_bar/preview"' in r.text
    assert engine._briefings["fcc_bar"].html_content == stored, \
        "the stored page, which is also the e-mail body, is not modified"

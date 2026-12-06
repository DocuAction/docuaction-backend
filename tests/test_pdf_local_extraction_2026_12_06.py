"""Uploaded PDFs: local text extraction, limits, typed outcomes, no external transfer by default.

Every PDF here is generated in the test (reportlab / pypdf). No real document
is used. The AI provider is replaced by a stub module that fails the test if
it is ever constructed, so "nothing was sent" is asserted, not assumed.
"""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import io
import re
import sys
import types
from pathlib import Path

import pytest
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from app.core.config import settings
from app.services import ai_engine, doc_extract, document_extractor, document_processor, pdf_text
from app.services.pdf_text import DocumentExtractionError, PdfLimits, PdfStatus, extract_pdf_text

ROOT = Path(__file__).resolve().parent.parent
WORDS = [f"word{i:03d}" for i in range(60)]


# ── synthetic PDFs ──────────────────────────────────────────────────────────

def _text_pdf(path: Path, pages: list[list[str]]) -> Path:
    c = canvas.Canvas(str(path), pagesize=letter)
    for words in pages:
        y = 740
        for i in range(0, len(words), 8):
            c.drawString(72, y, " ".join(words[i:i + 8]))
            y -= 16
        c.showPage()
    c.save()
    return path


def _image_only_pdf(path: Path) -> Path:
    """A 'scan': one page that is a picture and has no text layer."""
    from PIL import Image

    c = canvas.Canvas(str(path), pagesize=letter)
    c.drawInlineImage(Image.new("RGB", (200, 120), (120, 120, 120)), 72, 500, width=200, height=120)
    c.showPage()
    c.save()
    return path


def _encrypted_pdf(path: Path, source: Path, user_password: str, owner_password: str = "owner-secret") -> Path:
    from pypdf import PdfReader, PdfWriter

    writer = PdfWriter()
    for page in PdfReader(str(source)).pages:
        writer.add_page(page)
    writer.encrypt(user_password=user_password, owner_password=owner_password, algorithm="AES-256")
    with open(path, "wb") as handle:
        writer.write(handle)
    return path


def _zero_page_pdf(path: Path) -> Path:
    from pypdf import PdfWriter

    with open(path, "wb") as handle:
        PdfWriter().write(handle)
    return path


def _limits(**overrides) -> PdfLimits:
    return dataclasses.replace(pdf_text.current_limits(), **overrides)


# ── provider stub: constructing a client is a test failure ──────────────────

@pytest.fixture
def provider(monkeypatch):
    """Replaces the `anthropic` module. `calls` records every client creation
    and request; tests that expect no transfer assert it stays empty."""
    calls: list = []

    class _Messages:
        def create(self, **kwargs):
            calls.append(("create", kwargs.get("model")))
            return types.SimpleNamespace(content=[types.SimpleNamespace(text="stub ocr text " * 10)])

    class _Client:
        def __init__(self, **kwargs):
            calls.append(("client", None))
            self.messages = _Messages()

    monkeypatch.setitem(sys.modules, "anthropic", types.SimpleNamespace(Anthropic=_Client))
    return calls


@pytest.fixture
def ocr_off(monkeypatch):
    monkeypatch.setattr(settings, "DOCUMENT_EXTERNAL_OCR_ENABLED", False, raising=False)


@pytest.fixture
def cp1252_on(monkeypatch):
    """Windows-1252 reading is off by default; tests of that reading turn it on."""
    monkeypatch.setattr(settings, "TEXT_LEGACY_CP1252_ENABLED", True, raising=False)


@pytest.fixture
def ocr_on(monkeypatch):
    monkeypatch.setattr(settings, "DOCUMENT_EXTERNAL_OCR_ENABLED", True, raising=False)
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "not-a-real-key", raising=False)


def _run(coro):
    return asyncio.run(coro)


# ── defaults ────────────────────────────────────────────────────────────────

def test_external_ocr_is_off_by_default_and_limits_are_set():
    from app.core.config import Settings

    fields = Settings.model_fields
    assert fields["DOCUMENT_EXTERNAL_OCR_ENABLED"].default is False
    assert fields["PDF_MAX_FILE_BYTES"].default == 25 * 1024 * 1024
    assert fields["PDF_MAX_PAGES"].default == 500
    assert fields["PDF_MAX_EXTRACTED_CHARS"].default == 1_000_000
    assert fields["PDF_MAX_SECONDS"].default == 20.0
    assert fields["PDF_MAX_CONCURRENT"].default == 2


@pytest.mark.parametrize("value", ["true", "1", 1, "yes", None, object()])
def test_switch_requires_a_real_boolean_true(monkeypatch, value):
    monkeypatch.setattr(settings, "DOCUMENT_EXTERNAL_OCR_ENABLED", value, raising=False)
    assert pdf_text.external_ocr_enabled() is False


def test_no_module_under_app_imports_pypdf2():
    offenders = []
    for py in (ROOT / "app").rglob("*.py"):
        tree = ast.parse(py.read_text(encoding="utf-8", errors="ignore"))
        for node in ast.walk(tree):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else (
                [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
            if any(n.split(".")[0] == "PyPDF2" for n in names):
                offenders.append(f"{py.name}:{node.lineno}")
    assert offenders == []


# ── pdf_text: outcomes ──────────────────────────────────────────────────────

def test_text_pdf_is_extracted_locally(tmp_path):
    result = extract_pdf_text(_text_pdf(tmp_path / "t.pdf", [WORDS]))
    assert result.status is PdfStatus.TEXT_EXTRACTED and result.ok
    assert result.pages == 1 and result.pages_read == 1 and not result.truncated
    assert result.text.startswith("[Page 1]\n")
    assert result.text.split()[2:] == WORDS
    assert "%PDF" not in result.text


def test_multi_page_pdf_keeps_page_order_and_markers(tmp_path):
    result = extract_pdf_text(_text_pdf(tmp_path / "m.pdf", [WORDS, ["second"] + WORDS[:30], ["third"] + WORDS[:30]]))
    assert result.status is PdfStatus.TEXT_EXTRACTED and result.pages == 3
    assert re.findall(r"\[Page (\d)\]", result.text) == ["1", "2", "3"]
    assert result.text.index("second") < result.text.index("third")


def test_over_page_limit_is_refused_not_partially_read(tmp_path):
    pdf = _text_pdf(tmp_path / "p.pdf", [WORDS, WORDS, WORDS])
    result = extract_pdf_text(pdf, _limits(max_pages=2))
    assert (result.status, result.limit, result.text) == (PdfStatus.LIMIT_EXCEEDED, "pages", "")
    assert result.pages == 3 and result.pages_read == 0
    assert extract_pdf_text(pdf, _limits(max_pages=3)).ok


def test_over_file_size_limit_is_refused_before_parsing(tmp_path, monkeypatch):
    pdf = _text_pdf(tmp_path / "s.pdf", [WORDS])

    def _no_worker(*args, **kwargs):
        raise AssertionError("the parser must not start for an oversize file")

    monkeypatch.setattr(pdf_text, "_run_worker", _no_worker)
    result = extract_pdf_text(pdf, _limits(max_file_bytes=pdf.stat().st_size - 1))
    assert (result.status, result.limit) == (PdfStatus.LIMIT_EXCEEDED, "file_size")


def test_character_limit_truncates_and_flags(tmp_path):
    pdf = _text_pdf(tmp_path / "c.pdf", [WORDS, WORDS, WORDS])
    result = extract_pdf_text(pdf, _limits(max_chars=200))
    assert result.status is PdfStatus.TEXT_EXTRACTED
    assert result.truncated is True and result.limit == "chars"
    assert 0 < len(result.text) <= 200
    assert result.pages == 3 and result.pages_read < 3


def test_time_limit_is_enforced(tmp_path):
    pdf = _text_pdf(tmp_path / "w.pdf", [WORDS] * 5)
    result = extract_pdf_text(pdf, _limits(max_seconds=1e-9))
    assert (result.status, result.limit, result.text) == (PdfStatus.LIMIT_EXCEEDED, "time", "")


def test_hung_parser_process_is_killed(tmp_path, monkeypatch):
    """The wall-clock guard is the parent killing the child, not the child's goodwill."""
    hang = tmp_path / "hang.py"
    hang.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
    monkeypatch.setattr(pdf_text, "_WORKER", hang)
    monkeypatch.setattr(pdf_text, "worker_ready", lambda: True)
    pdf = _text_pdf(tmp_path / "h.pdf", [WORDS])
    import time

    started = time.monotonic()
    result = extract_pdf_text(pdf, _limits(max_seconds=0.5))
    assert (result.status, result.limit) == (PdfStatus.LIMIT_EXCEEDED, "time")
    assert time.monotonic() - started < 15


def test_lowered_pypdf_stream_limit_fires(tmp_path):
    """Decompression-bomb guard: a stream that inflates past PDF_MAX_STREAM_BYTES is not read."""
    pdf = _text_pdf(tmp_path / "z.pdf", [WORDS * 20])
    assert extract_pdf_text(pdf).ok
    result = extract_pdf_text(pdf, _limits(max_stream_bytes=2000))
    assert (result.status, result.limit, result.text) == (PdfStatus.LIMIT_EXCEEDED, "parser", "")


def test_password_protected_pdf_is_encrypted_status(tmp_path):
    plain = _text_pdf(tmp_path / "plain.pdf", [WORDS])
    result = extract_pdf_text(_encrypted_pdf(tmp_path / "e.pdf", plain, user_password="open-sesame"))
    assert (result.status, result.text, result.reason) == (PdfStatus.ENCRYPTED, "", "password_required")


def test_owner_password_only_pdf_opens_with_empty_password(tmp_path):
    plain = _text_pdf(tmp_path / "plain.pdf", [WORDS])
    result = extract_pdf_text(_encrypted_pdf(tmp_path / "o.pdf", plain, user_password=""))
    assert result.status is PdfStatus.TEXT_EXTRACTED and WORDS[0] in result.text


def test_truncated_pdf_is_malformed(tmp_path):
    whole = _text_pdf(tmp_path / "w.pdf", [WORDS, WORDS]).read_bytes()
    cut = tmp_path / "cut.pdf"
    cut.write_bytes(whole[: len(whole) // 3])
    result = extract_pdf_text(cut)
    assert (result.status, result.text, result.reason) == (PdfStatus.MALFORMED, "", "parse_error")


def test_pdf_header_with_garbage_body_is_malformed(tmp_path):
    bad = tmp_path / "g.pdf"
    bad.write_bytes(b"%PDF-1.7\n" + b"\x00\xff garbage that is not pdf syntax " * 200)
    result = extract_pdf_text(bad)
    assert (result.status, result.text) == (PdfStatus.MALFORMED, "")


@pytest.mark.parametrize("content", [b"", b"plain text, not a pdf at all " * 10])
def test_non_pdf_content_is_malformed_without_starting_the_parser(tmp_path, monkeypatch, content):
    bad = tmp_path / "n.pdf"
    bad.write_bytes(content)
    monkeypatch.setattr(pdf_text, "_run_worker", lambda *a, **k: (_ for _ in ()).throw(AssertionError("parser started")))
    result = extract_pdf_text(bad)
    assert (result.status, result.reason) == (PdfStatus.MALFORMED, "not_a_pdf")


def test_missing_file_is_a_status_not_an_exception(tmp_path):
    assert extract_pdf_text(tmp_path / "absent.pdf").status is PdfStatus.MALFORMED


def test_image_only_pdf_has_no_extractable_text(tmp_path):
    result = extract_pdf_text(_image_only_pdf(tmp_path / "scan.pdf"))
    assert (result.status, result.text, result.pages) == (PdfStatus.NO_EXTRACTABLE_TEXT, "", 1)


def test_zero_page_pdf_has_no_extractable_text(tmp_path):
    result = extract_pdf_text(_zero_page_pdf(tmp_path / "zero.pdf"))
    assert (result.status, result.reason, result.text, result.pages) == (PdfStatus.NO_EXTRACTABLE_TEXT, "no_pages", "", 0)


def test_text_below_minimum_is_no_extractable_text(tmp_path):
    result = extract_pdf_text(_text_pdf(tmp_path / "tiny.pdf", [["hi"]]))
    assert result.status is PdfStatus.NO_EXTRACTABLE_TEXT and result.text == ""


# ── pdf_text: the child process ─────────────────────────────────────────────

def test_parser_process_inherits_no_application_secret(tmp_path, monkeypatch):
    seen = {}
    real_popen = pdf_text.subprocess.Popen

    def _spy(argv, **kwargs):
        seen.update(argv=argv, env=kwargs.get("env"), shell=kwargs.get("shell", False), stdin=kwargs.get("stdin"))
        return real_popen(argv, **kwargs)

    monkeypatch.setenv("SECRET_KEY", "s" * 64)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-real-key")
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://test:test@127.0.0.1:5432/test")
    monkeypatch.setattr(pdf_text.subprocess, "Popen", _spy)

    assert extract_pdf_text(_text_pdf(tmp_path / "t.pdf", [WORDS])).ok
    assert isinstance(seen["argv"], list) and seen["argv"][1] == "-I" and seen["shell"] is False
    assert seen["stdin"] == pdf_text.subprocess.DEVNULL
    assert {k.upper() for k in seen["env"]} <= {"SYSTEMROOT", "PATH", "LANG", "LC_ALL", "TEMP", "TMP"}
    assert not any("KEY" in k.upper() or "DATABASE" in k.upper() or "SECRET" in k.upper() for k in seen["env"])


def test_worker_script_imports_only_stdlib_and_pypdf():
    tree = ast.parse((ROOT / "app" / "services" / "pdf_text_worker.py").read_text(encoding="utf-8"))
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            roots.add((node.module or "").split(".")[0])
    assert roots <= {"io", "json", "sys", "time", "resource", "pypdf"}


@pytest.mark.parametrize("stdout", [
    b"", b"not json", b'{"status": "ocr_disabled", "text": "x"}', b'{"status": "bogus"}',
    b'{"status": "text_extracted", "text": 5}', b'{"status": "malformed", "text": "%PDF-1.4 raw", "reason": "C:/secret/path"}',
])
def test_untrusted_worker_output_never_becomes_text(tmp_path, monkeypatch, stdout):
    fake = tmp_path / "fake.py"
    fake.write_text(f"import sys\nsys.stdout.buffer.write({stdout!r})\n", encoding="utf-8")
    monkeypatch.setattr(pdf_text, "_WORKER", fake)
    monkeypatch.setattr(pdf_text, "worker_ready", lambda: True)
    result = extract_pdf_text(_text_pdf(tmp_path / "t.pdf", [WORDS]))
    assert result.status in (PdfStatus.MALFORMED, PdfStatus.NO_EXTRACTABLE_TEXT)
    assert result.text == ""
    assert result.reason in (None, "parse_error", "worker_failed", "worker_output_rejected", "no_text_layer")


def test_oversized_worker_output_is_rejected(tmp_path, monkeypatch):
    fake = tmp_path / "big.py"
    fake.write_text("import sys\nsys.stdout.buffer.write(b'x' * 5_000_000)\n", encoding="utf-8")
    monkeypatch.setattr(pdf_text, "_WORKER", fake)
    monkeypatch.setattr(pdf_text, "worker_ready", lambda: True)
    result = extract_pdf_text(_text_pdf(tmp_path / "t.pdf", [WORDS]), _limits(max_chars=1000))
    assert result.status is PdfStatus.MALFORMED and result.text == ""


def test_no_free_parser_slot_is_busy_not_queued_forever(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "PDF_MAX_CONCURRENT", 1, raising=False)
    slots = pdf_text._worker_slots()
    assert slots.acquire(timeout=1)
    try:
        result = extract_pdf_text(_text_pdf(tmp_path / "t.pdf", [WORDS]), _limits(max_seconds=0.2))
    finally:
        slots.release()
    # Its own status: "busy" is about this service, not about the document.
    assert (result.status, result.limit, result.text) == (PdfStatus.READER_BUSY, None, "")
    error = DocumentExtractionError(result.status, result.limit)
    assert (error.http_status, error.code, error.transient, error.retry_after) == (
        503, "DOCUMENT_READER_BUSY", True, 5)


# ── document_extractor (the route path) with the switch OFF ─────────────────

def test_extractor_returns_text_for_text_pdf_without_any_transfer(tmp_path, provider, ocr_off):
    pdf = _text_pdf(tmp_path / "t.pdf", [WORDS])
    text = _run(document_extractor.extract_text(str(pdf), "pdf"))
    assert text.split()[2:] == WORDS and provider == []


@pytest.mark.parametrize("make, status", [
    ("scan", PdfStatus.NO_EXTRACTABLE_TEXT),
    ("encrypted", PdfStatus.ENCRYPTED),
    ("garbage", PdfStatus.MALFORMED),
])
def test_extractor_raises_typed_status_and_sends_nothing(tmp_path, provider, ocr_off, make, status):
    if make == "scan":
        pdf = _image_only_pdf(tmp_path / "s.pdf")
    elif make == "encrypted":
        pdf = _encrypted_pdf(tmp_path / "e.pdf", _text_pdf(tmp_path / "p.pdf", [WORDS]), "pw")
    else:
        pdf = tmp_path / "g.pdf"
        pdf.write_bytes(b"this is not a pdf " * 50)
    hook_calls = []

    async def _hook(**kwargs):
        hook_calls.append(kwargs)

    with pytest.raises(DocumentExtractionError) as exc:
        _run(document_extractor.extract_text(str(pdf), "pdf", transfer_audit=_hook))
    assert exc.value.status is status
    assert provider == [] and hook_calls == []


def test_low_text_pdf_keeps_its_local_text_and_is_not_sent(tmp_path, provider, ocr_off, monkeypatch):
    async def _forbidden(*args, **kwargs):
        raise AssertionError("_ocr_pdf_with_vision called with the switch off")

    monkeypatch.setattr(document_extractor, "_ocr_pdf_with_vision", _forbidden)
    pdf = _text_pdf(tmp_path / "l.pdf", [WORDS[:10]])
    text = _run(document_extractor.extract_text(str(pdf), "pdf"))
    assert text.split()[2:] == WORDS[:10] and provider == []


def test_ocr_functions_refuse_when_called_directly_with_switch_off(tmp_path, provider, ocr_off):
    pdf = _image_only_pdf(tmp_path / "s.pdf")

    async def _hook(**kwargs):
        raise AssertionError("audit hook reached with the switch off")

    for call in (
        lambda: document_extractor._ocr_pdf_with_vision(pdf, _hook),
        lambda: document_extractor._ocr_with_claude_vision(b"\x89PNG....", "png", "x", _hook),
        lambda: document_extractor._read_image(pdf, "png", _hook),
    ):
        with pytest.raises(DocumentExtractionError) as exc:
            _run(call())
        assert exc.value.status is PdfStatus.OCR_DISABLED
    assert provider == []


@pytest.mark.parametrize("file_type", ["png", "jpg", "jpeg", "tiff", "bmp"])
def test_image_upload_is_ocr_disabled_and_not_sent(tmp_path, provider, ocr_off, file_type):
    from PIL import Image

    img = tmp_path / f"i.{file_type}"
    Image.new("RGB", (20, 20), (1, 2, 3)).save(img, format="PNG")
    with pytest.raises(DocumentExtractionError) as exc:
        _run(document_extractor.extract_text(str(img), file_type))
    assert exc.value.status is PdfStatus.OCR_DISABLED and exc.value.http_status == 422
    assert provider == []


@pytest.mark.parametrize("declared", ["txt", "csv", "docx", "xlsx", "weird", None])
def test_pdf_bytes_are_never_decoded_as_text_whatever_the_declared_type(tmp_path, provider, ocr_off, declared):
    """The raw-bytes-as-text path is gone: content decides, not the label."""
    src = _image_only_pdf(tmp_path / "s.pdf")
    disguised = tmp_path / ("upload." + (declared or "txt"))
    disguised.write_bytes(src.read_bytes())
    with pytest.raises(DocumentExtractionError) as exc:
        _run(document_extractor.extract_text(str(disguised), declared))
    assert exc.value.status is PdfStatus.NO_EXTRACTABLE_TEXT
    assert provider == []


def test_text_pdf_named_txt_yields_extracted_text_not_pdf_syntax(tmp_path, ocr_off):
    disguised = tmp_path / "upload.txt"
    disguised.write_bytes(_text_pdf(tmp_path / "t.pdf", [WORDS]).read_bytes())
    text = _run(document_extractor.extract_text(str(disguised), "txt"))
    assert WORDS[0] in text and "%PDF" not in text and "endobj" not in text


def test_binary_file_declared_as_text_is_refused(tmp_path):
    blob = tmp_path / "b.txt"
    blob.write_bytes(bytes(range(256)) * 20)
    with pytest.raises(DocumentExtractionError) as exc:
        _run(document_extractor.extract_text(str(blob), "txt"))
    assert exc.value.status is PdfStatus.UNSUPPORTED_CONTENT


def test_plain_text_still_reads(tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("caf\u00e9 " + " ".join(WORDS), encoding="utf-8")
    assert _run(document_extractor.extract_text(str(f), "txt")).startswith("caf\u00e9 word000")


def test_unknown_type_is_refused_not_read_as_text(tmp_path):
    f = tmp_path / "a.bin"
    f.write_text("some text", encoding="utf-8")
    with pytest.raises(DocumentExtractionError) as exc:
        _run(document_extractor.extract_text(str(f), "bin"))
    assert exc.value.status is PdfStatus.UNSUPPORTED_CONTENT


def test_extractor_source_has_no_bracket_sentinel_returns_or_raw_fallbacks():
    src = (ROOT / "app" / "services" / "document_extractor.py").read_text(encoding="utf-8")
    assert not re.search(r'return f?"\[', src)
    assert src.count("to_thread(_read_txt, path)") == 1 and "_read_txt(path)" not in src.replace("def _read_txt(path", "")   # only the txt branch, off the loop
    assert "PyPDF2" not in src
    # No decode that cannot fail, and no decode that drops what it cannot read.
    assert "latin-1" not in src and "latin1" not in src and "iso-8859" not in src.lower()
    assert 'errors="ignore"' not in src and 'errors="replace"' not in src


# ── document_extractor with the switch ON ───────────────────────────────────

def test_switch_on_without_audit_hook_still_sends_nothing(tmp_path, provider, ocr_on):
    with pytest.raises(DocumentExtractionError) as exc:
        _run(document_extractor.extract_text(str(_image_only_pdf(tmp_path / "s.pdf")), "pdf"))
    assert exc.value.status is PdfStatus.NO_EXTRACTABLE_TEXT and provider == []


def test_switch_on_with_hook_audits_before_the_transfer(tmp_path, provider, ocr_on):
    pdf = _image_only_pdf(tmp_path / "s.pdf")
    order = []

    async def _hook(**kwargs):
        assert provider == [], "audit event must be written before the provider is contacted"
        order.append(kwargs)

    text = _run(document_extractor.extract_text(str(pdf), "pdf", transfer_audit=_hook))
    assert text.startswith("stub ocr text")
    assert len(order) == 1 and order[0]["kind"] == "pdf"
    assert order[0]["size_bytes"] == pdf.stat().st_size and len(order[0]["sha256"]) == 64
    assert [c[0] for c in provider] == ["client", "create"]


def test_switch_on_audit_failure_blocks_the_transfer(tmp_path, provider, ocr_on):
    async def _hook(**kwargs):
        raise RuntimeError("audit store unavailable")

    with pytest.raises(RuntimeError):
        _run(document_extractor.extract_text(str(_image_only_pdf(tmp_path / "s.pdf")), "pdf", transfer_audit=_hook))
    assert provider == []


def test_switch_on_text_pdf_is_still_local(tmp_path, provider, ocr_on):
    async def _hook(**kwargs):
        raise AssertionError("no transfer is needed for a text PDF")

    text = _run(document_extractor.extract_text(str(_text_pdf(tmp_path / "t.pdf", [WORDS])), "pdf", transfer_audit=_hook))
    assert WORDS[0] in text and provider == []


def test_switch_on_provider_failure_is_a_status_not_document_text(tmp_path, ocr_on, monkeypatch):
    class _Boom:
        def __init__(self, **kwargs):
            raise RuntimeError("provider down: secret detail")

    monkeypatch.setitem(sys.modules, "anthropic", types.SimpleNamespace(Anthropic=_Boom))

    async def _hook(**kwargs):
        return None

    with pytest.raises(DocumentExtractionError) as exc:
        _run(document_extractor.extract_text(str(_image_only_pdf(tmp_path / "s.pdf")), "pdf", transfer_audit=_hook))
    assert exc.value.status is PdfStatus.NO_EXTRACTABLE_TEXT
    assert "secret" not in exc.value.user_message


# ── what a route answers ────────────────────────────────────────────────────

def _probe_client():
    """A bare app carrying the real application's exception handlers."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.main import app as real_app

    probe = FastAPI()
    for exc_class, handler in real_app.exception_handlers.items():
        probe.add_exception_handler(exc_class, handler)

    @probe.get("/probe/{status}")
    async def _probe(status: str, limit: str = ""):
        try:
            raise DocumentExtractionError(PdfStatus(status), limit or None)
        except DocumentExtractionError as e:
            return document_extractor.extraction_error_response(e)

    return TestClient(probe)


@pytest.mark.parametrize("status, limit, http, code, retry_after", [
    (PdfStatus.NO_EXTRACTABLE_TEXT, "", 400, "DOCUMENT_NO_EXTRACTABLE_TEXT", None),
    (PdfStatus.ENCRYPTED, "", 422, "DOCUMENT_ENCRYPTED", None),
    (PdfStatus.MALFORMED, "", 422, "DOCUMENT_MALFORMED", None),
    (PdfStatus.OCR_DISABLED, "", 422, "DOCUMENT_OCR_DISABLED", None),
    (PdfStatus.UNSUPPORTED_CONTENT, "", 422, "DOCUMENT_UNSUPPORTED_CONTENT", None),
    (PdfStatus.LIMIT_EXCEEDED, "pages", 413, "DOCUMENT_LIMIT_EXCEEDED", None),
    (PdfStatus.READER_BUSY, "", 503, "DOCUMENT_READER_BUSY", "5"),
    (PdfStatus.SERVICE_UNAVAILABLE, "", 503, "DOCUMENT_SERVICE_UNAVAILABLE", "60"),
    (PdfStatus.USER_BUSY, "", 429, "DOCUMENT_USER_BUSY", "5"),
])
def test_rendered_response_carries_status_message_code_and_retry(status, limit, http, code, retry_after):
    """The response a client receives, not the exception object."""
    response = _probe_client().get(f"/probe/{status.value}", params={"limit": limit})
    body = response.json()
    assert response.status_code == http
    extra = {"retry_after_seconds"} if retry_after else set()
    if status is PdfStatus.LIMIT_EXCEEDED:
        extra = {"limit", "limit_value", "limit_unit"}
        assert (body["limit"], body["limit_value"], body["limit_unit"]) == (
            "pages", pdf_text.current_limits().max_pages, "pages")
    assert set(body) == {"error", "code", "request_id"} | extra
    assert body.get("retry_after_seconds") == (int(retry_after) if retry_after else None)
    assert body["code"] == code and body["error"] == pdf_text.USER_MESSAGES[status]
    assert len(body["error"]) > 30 and body["request_id"]
    assert not re.search(r"[A-Za-z]:\\|/tmp|\.pdf\b|Traceback|pypdf|internal error", body["error"])
    assert response.headers.get("retry-after") == retry_after


def test_transient_messages_do_not_blame_the_document():
    busy = pdf_text.USER_MESSAGES[PdfStatus.READER_BUSY]
    down = pdf_text.USER_MESSAGES[PdfStatus.SERVICE_UNAVAILABLE]
    assert "busy" in busy and "again" in busy
    assert "unavailable" in down and "damaged" not in down and "could not be read" not in down
    for status in PdfStatus:
        transient = DocumentExtractionError(status).transient
        assert transient is (status in (PdfStatus.READER_BUSY, PdfStatus.SERVICE_UNAVAILABLE, PdfStatus.USER_BUSY))


@pytest.mark.parametrize("relative, expected", [
    ("app/api/routes.py", 2), ("app/api/wow_routes.py", 2), ("app/api/healthcare_claims_routes.py", 1),
])
def test_every_caller_handles_the_typed_outcome_before_its_generic_handler(relative, expected):
    src = (ROOT / relative).read_text(encoding="utf-8")
    blocks = re.findall(
        r"await extract_text\(.*?except DocumentExtractionError as e:.*?except Exception as e:", src, flags=re.S)
    assert len(blocks) == expected
    assert src.count("await extract_text(") == expected
    assert src.count("transfer_audit=make_transfer_audit(db, user, doc)") == expected
    assert src.count("return extraction_error_response(e, document_id=doc.id)") == expected
    assert "Failed to read document: {str(e)}" not in src and "{doc.filename}: {str(e)}" not in src


# ── document_processor / ai_engine (no audit hook: never external) ──────────

def test_processor_text_pdf(tmp_path, provider, ocr_on):
    result = document_processor.extract_text(str(_text_pdf(tmp_path / "t.pdf", [WORDS, WORDS])))
    assert (result["method"], result["status"], result["pages"], result["word_count"]) == (
        "text_extraction", "text_extracted", 2, 124)
    assert provider == []


@pytest.mark.parametrize("kind, status", [("scan", "no_extractable_text"), ("encrypted", "encrypted"), ("garbage", "malformed")])
def test_processor_never_transfers_even_with_the_switch_on(tmp_path, provider, ocr_on, kind, status):
    if kind == "scan":
        pdf = _image_only_pdf(tmp_path / "s.pdf")
    elif kind == "encrypted":
        pdf = _encrypted_pdf(tmp_path / "e.pdf", _text_pdf(tmp_path / "p.pdf", [WORDS]), "pw")
    else:
        pdf = tmp_path / "g.pdf"
        pdf.write_bytes(b"not a pdf " * 100)
    result = document_processor.extract_text(str(pdf))
    assert (result["method"], result["status"], result["text"], result["word_count"]) == ("failed", status, "", 0)
    assert result["error"] and provider == []


def test_processor_image_is_ocr_disabled_even_with_the_switch_on(tmp_path, provider, ocr_on):
    img = tmp_path / "i.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    result = document_processor.extract_text(str(img))
    assert (result["status"], result["text"]) == ("ocr_disabled", "") and provider == []
    assert not hasattr(document_processor, "_claude_vision_pdf")


def test_ai_engine_file_fallback_never_returns_pdf_source(tmp_path, provider, ocr_on, monkeypatch):
    scan = _image_only_pdf(tmp_path / "s.pdf")
    assert ai_engine._try_extract_text(str(scan)) == ""

    def _down(path):
        raise RuntimeError("processor unavailable")

    monkeypatch.setattr(document_processor, "extract_text", _down)
    assert ai_engine._try_extract_text(str(_text_pdf(tmp_path / "t.pdf", [WORDS]))) == ""
    disguised = tmp_path / "d.txt"
    disguised.write_bytes(scan.read_bytes())
    assert ai_engine._try_extract_text(str(disguised)) == ""
    binary = tmp_path / "x.docx"
    binary.write_bytes(b"PK\x03\x04" + b"word " * 200)
    assert ai_engine._try_extract_text(str(binary)) == ""
    assert provider == []


def test_ai_engine_refuses_pdf_source_passed_as_document_text(tmp_path, monkeypatch):
    """Tripwire: bytes-as-text must not reach masking or the model, whoever the caller is."""
    raw = _text_pdf(tmp_path / "t.pdf", [WORDS]).read_bytes().decode("latin-1")
    assert len(raw.split()) > 50
    reached = []

    async def _model(*args, **kwargs):
        reached.append("model")
        raise AssertionError("model called with raw PDF source")

    def _mask(text):
        reached.append(("mask", text))
        return text, 0

    monkeypatch.setattr(ai_engine, "_call_model", _model, raising=False)
    monkeypatch.setattr(ai_engine, "mask_pii", _mask)
    result = _run(ai_engine.process_document(document_text=raw, action_type="summary"))
    assert result["_meta"]["status"] == "no_text" and result["_meta"]["model_used"] == "none"
    assert reached == [("mask", "")]


def test_looks_like_pdf_source(tmp_path):
    source = _text_pdf(tmp_path / "t.pdf", [WORDS]).read_bytes().decode("latin-1")
    assert pdf_text.looks_like_pdf_source(source)
    assert pdf_text.looks_like_pdf_source("%PDF-1.4\n1 0 obj\n<< >>\nendobj\n")
    # Anywhere in the string, not only at the start.
    assert pdf_text.looks_like_pdf_source("ordinary words. " * 5000 + source)
    assert not pdf_text.looks_like_pdf_source("A report about the PDF format and its history. " * 20)
    assert not pdf_text.looks_like_pdf_source(None)


@pytest.mark.parametrize("text", [
    "Files in this format begin with the marker %PDF- followed by a version number. " * 5,
    "Context: the vendor says the header %PDF-1.7 is missing and the file ends without %%EOF.\n\n" + " ".join(WORDS),
    "Section 3 lists 4 objects. The %PDF- prefix is described in the annex. " * 5,
])
def test_text_that_only_mentions_the_marker_is_not_refused(tmp_path, monkeypatch, text):
    """A document about the format, or a context note in front of the text, is still text."""
    assert not pdf_text.looks_like_pdf_source(text)
    f = tmp_path / "about.txt"
    f.write_bytes(text.encode("utf-8"))
    assert _run(document_extractor.extract_text(str(f), "txt")) == text

    reached = []

    def _mask(value):
        reached.append(value)
        raise RuntimeError("stop after masking")

    monkeypatch.setattr(ai_engine, "mask_pii", _mask)
    try:
        _run(ai_engine.process_document(document_text=text, action_type="summary"))
    except Exception:  # noqa: BLE001 - only the text that reached masking matters here
        pass
    assert reached and reached[0] == text


def test_no_text_answer_does_not_promise_image_ocr():
    result = _run(ai_engine.process_document(document_text="", action_type="summary"))
    assert result["_meta"]["status"] == "no_text"
    advice = " ".join(str(v) for v in result.get("recommendations", [])).lower()
    assert "vision" not in advice and "png/jpg" not in advice and "will use" not in advice
    src = (ROOT / "app" / "services" / "ai_engine.py").read_text(encoding="utf-8")
    assert "the system will use vision OCR" not in src


# ── doc_extract (used by routers that are not mounted in app.main) ──────────

def test_doc_extract_pdf_goes_through_the_limited_extractor(tmp_path):
    data = _text_pdf(tmp_path / "t.pdf", [WORDS]).read_bytes()
    assert WORDS[0] in doc_extract.extract_text(data, "resume.pdf")
    assert WORDS[0] in doc_extract.extract_text(data, "resume.txt")      # content decides
    with pytest.raises(DocumentExtractionError) as exc:
        doc_extract.extract_text(_image_only_pdf(tmp_path / "s.pdf").read_bytes(), "scan.pdf")
    assert exc.value.status is PdfStatus.NO_EXTRACTABLE_TEXT


@pytest.mark.parametrize("name", ["sheet.xlsx", "sheet.xls", "thing.bin", "noext"])
def test_doc_extract_never_decodes_binary_types_as_text(name):
    with pytest.raises(DocumentExtractionError):
        doc_extract.extract_text(b"PK\x03\x04 some bytes \xff\xfe", name)
    with pytest.raises(DocumentExtractionError):
        doc_extract.extract_text(b"\x00\x01\x02 binary", "notes.txt")
    assert doc_extract.extract_text("plain caf\u00e9".encode("utf-8"), "notes.txt") == "plain caf\u00e9"


# ── text and CSV uploads: the whole file is checked, decoding is strict ─────

def _ascii_pdf_source() -> bytes:
    """PDF syntax with no binary bytes at all (so only the syntax check can catch it)."""
    return (b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
            b"2 0 obj\n<< /Type /Pages /Kids [] /Count 0 >>\nendobj\n"
            b"xref\n0 3\ntrailer\n<< /Root 1 0 R /Size 3 >>\nstartxref\n120\n%%EOF\n")


def _refused(path, declared) -> DocumentExtractionError:
    with pytest.raises(DocumentExtractionError) as exc:
        _run(document_extractor.extract_text(str(path), declared))
    return exc.value


@pytest.mark.parametrize("preamble_bytes", [2_000, 9_000, 70_000, 400_000])
@pytest.mark.parametrize("kind", ["real", "ascii"])
def test_text_preamble_then_pdf_is_refused_wherever_the_pdf_starts(tmp_path, provider, ocr_off, preamble_bytes, kind):
    body = _text_pdf(tmp_path / "t.pdf", [WORDS]).read_bytes() if kind == "real" else _ascii_pdf_source()
    line = b"An ordinary line of report text for the preamble.\n"
    f = tmp_path / "notes.txt"
    f.write_bytes(line * (preamble_bytes // len(line) + 1) + body)
    assert _refused(f, "txt").status is PdfStatus.UNSUPPORTED_CONTENT
    assert _refused(f, "csv").status is PdfStatus.UNSUPPORTED_CONTENT
    assert document_processor.extract_text(str(f))["text"] == ""
    assert ai_engine._try_extract_text(str(f)) == ""
    with pytest.raises(DocumentExtractionError):
        doc_extract.extract_text(f.read_bytes(), "notes.txt")
    assert provider == []


@pytest.mark.parametrize("blob", [
    bytes(range(1, 256)) * 40,                                   # NUL-free, every other byte value
    bytes([0x89]) + b"PNG\r\n\x1a\n" + bytes(range(0x80, 0x100)) * 60,
    b"readable start " * 800 + bytes([0xC3, 0x28, 0xA0, 0xA1, 0xFE, 0xFF]) * 50,   # invalid UTF-8, no controls
    b"readable start " * 6000 + b"\x01\x02\x03 tail",              # one control run beyond 64 KiB
])
@pytest.mark.parametrize("declared", ["txt", "csv"])
def test_nul_free_binary_declared_as_text_or_csv_is_refused(tmp_path, provider, blob, declared):
    assert b"\x00" not in blob
    f = tmp_path / f"blob.{declared}"
    f.write_bytes(blob)
    assert _refused(f, declared).status is PdfStatus.UNSUPPORTED_CONTENT
    assert document_processor.extract_text(str(f))["text"] == ""
    assert ai_engine._try_extract_text(str(f)) == ""
    assert provider == []


def test_binary_inside_a_csv_after_many_rows_is_refused(tmp_path):
    f = tmp_path / "rows.csv"
    f.write_bytes(b"id,name\n" + b"".join(b"%d,row\n" % i for i in range(5000)) + bytes(range(0x80, 0x100)) * 30)
    assert _refused(f, "csv").status is PdfStatus.UNSUPPORTED_CONTENT


def test_csv_reads_as_before(tmp_path):
    f = tmp_path / "ok.csv"
    f.write_text("id,name\n1,café\n2,\"a, b\"\n", encoding="utf-8-sig")
    assert _run(document_extractor.extract_text(str(f), "csv")) == "HEADERS: id | name\n1 | café\n2 | a, b"


@pytest.mark.parametrize("encoding, ok", [("utf-8", True), ("utf-8-sig", True), ("utf-16", True),
                                          ("utf-16-le", False), ("utf-16-be", False), ("utf-32", False)])
def test_accepted_text_encodings(tmp_path, encoding, ok):
    text = "Résumé – notes\n" + " ".join(WORDS)
    f = tmp_path / "a.txt"
    f.write_bytes(text.encode(encoding))
    if ok:
        assert _run(document_extractor.extract_text(str(f), "txt")) == text
    else:
        assert _refused(f, "txt").status is PdfStatus.UNSUPPORTED_CONTENT


CP1252_SAMPLES = {
    "french": "Le r\u00e9sum\u00e9 du d\u00e9partement a \u00e9t\u00e9 re\u00e7u \u00e0 No\u00ebl ; l\u2019\u0153uvre co\u00fbte 1\u00a0250\u00a0\u20ac. "
              "\u00ab\u00a0Tr\u00e8s bien\u00a0\u00bb, dit-elle \u2014 \u00e7a va.\n" * 12,
    "german": "Die Gr\u00f6\u00dfe der Stra\u00dfe in K\u00f6ln betr\u00e4gt f\u00fcnf Meter; \u00dcbergabe \u201eheute\u201c \u2013 gepr\u00fcft.\n".replace("\u201e", "\u201c") * 12,
    "spanish": "\u00bfQu\u00e9 tal el ni\u00f1o? \u00a1Ma\u00f1ana llegar\u00e1 la se\u00f1ora Pe\u00f1a con el 1.\u00ba informe y la 2.\u00aa copia!\n" * 12,
    "typography": "Section \u00a7 4 \u2013 \u201cquoted\u201d and \u2018single\u2019 \u2026 \u00a9 2020 Acme\u2122 \u00ae 20\u00b0C \u00b1 2 \u00bd \u00d7 3 \u00f7 4 \u00b5m \u00a3 5 \u20ac 6\n" * 12,
    "rules": "Title\n" + "\u2014" * 40 + "\nBody caf\u00e9 text here\n" + "\u2022" * 12 + "\n" + "\u2026" * 6 + "\n" + " ".join(WORDS),
    "one_accent": " ".join(WORDS) + " caf\u00e9 " + " ".join(WORDS),
}


@pytest.mark.usefixtures("cp1252_on")
@pytest.mark.parametrize("name", sorted(CP1252_SAMPLES))
def test_windows_1252_text_is_read_and_the_decoding_is_recorded(tmp_path, caplog, name):
    from app.core.config import Settings

    assert Settings.model_fields["TEXT_LEGACY_CP1252_ENABLED"].default is False   # on here by fixture
    text = CP1252_SAMPLES[name]
    data = text.encode("cp1252")
    with pytest.raises(UnicodeDecodeError):
        data.decode("utf-8")                                      # so the legacy path is what reads it
    f = tmp_path / "legacy.txt"
    f.write_bytes(data)
    with caplog.at_level("INFO"):
        assert _run(document_extractor.extract_text(str(f), "txt")) == text
    assert pdf_text.decode_text_detailed(data) == (text, "cp1252")
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "decoded as cp1252" in logged and "decoding=cp1252" in logged
    assert "caf" not in logged and "sum" not in logged and "Stra" not in logged     # the decoding, never the content
    assert document_processor.extract_text(str(f))["encoding"] == "cp1252"
    assert doc_extract.extract_text(data, "legacy.txt") == text


def test_utf8_text_reports_utf8(tmp_path):
    assert pdf_text.decode_text_detailed("caf\u00e9 \u20ac".encode("utf-8")) == ("caf\u00e9 \u20ac", "utf-8")
    assert pdf_text.decode_text_detailed("caf\u00e9".encode("utf-16"))[1] == "utf-16"


@pytest.mark.usefixtures("cp1252_on")
def test_windows_1252_csv_is_read(tmp_path):
    rows = "Rapport des co\u00fbts\nnom;pr\u00e9nom;montant\nLef\u00e8vre;Zo\u00e9;12,50\u00a0\u20ac\nM\u00fcller;J\u00fcrgen;7\u00a0\u20ac\nTotal;;19,50\u00a0\u20ac\n"
    f = tmp_path / "export.csv"
    f.write_bytes(rows.encode("cp1252"))
    text = _run(document_extractor.extract_text(str(f), "csv"))
    assert "Lef\u00e8vre;Zo\u00e9" in text and "\u20ac" in text
    assert doc_extract.extract_text(rows.encode("cp1252"), "export.csv") == rows


def _high(n, seed=7):
    """n pseudo-random bytes in 0x80-0xFF with no cp1252-undefined value (worst case for the checks)."""
    import random
    rnd = random.Random(seed)
    allowed = [b for b in range(0x80, 0x100) if b not in (0x81, 0x8D, 0x8F, 0x90, 0x9D)]
    return bytes(rnd.choice(allowed) for _ in range(n))


CP1252_NEGATIVES = {
    # the shapes from the independent review
    "every_byte_value_nul_free": bytes(range(1, 256)) * 40,
    "png_header_then_high_bytes": bytes([0x89]) + b"PNG\r\n\x1a\n" + bytes(range(0x80, 0x100)) * 60,
    "text_then_invalid_utf8_no_controls": b"readable start " * 800 + bytes([0xC3, 0x28, 0xA0, 0xA1, 0xFE, 0xFF]) * 50,
    "text_then_one_control_run_past_64k": b"readable start " * 6000 + b"\x01\x02\x03 tail",
    # the earlier probe case: ordinary text preamble, then control-free binary
    "probe_text_preamble_then_binary": b"An ordinary line of report text for the preamble.\n" * 200 + _high(13_000),
    # further binary-shaped content with no control byte at all
    "all_high_bytes": _high(4000),
    "high_bytes_in_short_runs_between_spaces": b" ".join(_high(4, seed=i) for i in range(800)),
    "isolated_high_symbols": (b"word " + bytes([0x86]) + b" ") * 500,            # daggers: not text-like
    "isolated_high_letters_not_in_words": (b"12 " + bytes([0xD8]) + b" 34 ") * 500,
    "undefined_byte": b"caf\xe9 " * 500 + b"\x81",
    "jpeg_signature": b"plain words " * 300 + b"\xff\xd8\xff" + b"plain words " * 300,
    "zip_signature": b"plain caf\xe9 words " * 300 + b"PK\x03\x04",
    "gif_at_start": b"GIF89a" + b"caf\xe9 words " * 300,
    "pdf_marker_anywhere": b"caf\xe9 words " * 300 + b" %PDF-1.4 " + b"more words " * 50,
    "damaged_utf8": ("r\u00e9sum\u00e9 d\u00e9partement \u00e9t\u00e9 " * 200).encode("utf-8") + b"\xff",
    "mostly_high": (b"ab" + bytes([0xE9, 0xE8]) * 2) * 400,
}


@pytest.mark.usefixtures("cp1252_on")
@pytest.mark.parametrize("name", sorted(CP1252_NEGATIVES))
@pytest.mark.parametrize("declared", ["txt", "csv"])
def test_binary_shaped_content_is_still_refused_with_windows_1252_reading_on(tmp_path, provider, name, declared):
    from app.core.config import Settings

    assert Settings.model_fields["TEXT_LEGACY_CP1252_ENABLED"].default is False   # on here by fixture
    assert pdf_text._legacy_text_enabled() is True
    blob = CP1252_NEGATIVES[name]
    assert b"\x00" not in blob
    f = tmp_path / f"blob.{declared}"
    f.write_bytes(blob)
    assert _refused(f, declared).status is PdfStatus.UNSUPPORTED_CONTENT
    assert document_processor.extract_text(str(f))["text"] == ""
    assert ai_engine._try_extract_text(str(f)) == ""
    with pytest.raises(DocumentExtractionError):
        doc_extract.extract_text(blob, f"blob.{declared}")
    assert provider == []


@pytest.mark.parametrize("name", sorted(CP1252_SAMPLES))
@pytest.mark.parametrize("declared", ["txt", "csv"])
def test_windows_1252_reading_is_off_by_default_and_such_a_file_is_refused(tmp_path, provider, name, declared):
    """Prepared, not enabled: with no setting changed, only UTF-8 and UTF-16
    are read and a Windows-1252 file gets the typed "unsupported_content"."""
    from app.core.config import Settings

    assert Settings.model_fields["TEXT_LEGACY_CP1252_ENABLED"].default is False
    assert settings.TEXT_LEGACY_CP1252_ENABLED is False
    assert pdf_text._legacy_text_enabled() is False
    data = CP1252_SAMPLES[name].encode("cp1252")
    f = tmp_path / f"legacy.{declared}"
    f.write_bytes(data)
    refused = _refused(f, declared)
    assert refused.status is PdfStatus.UNSUPPORTED_CONTENT
    assert refused.code == "DOCUMENT_UNSUPPORTED_CONTENT" and refused.http_status == 422
    assert document_processor.extract_text(str(f))["text"] == ""
    assert ai_engine._try_extract_text(str(f)) == ""
    with pytest.raises(DocumentExtractionError) as exc:
        doc_extract.extract_text(data, f"legacy.{declared}")
    assert exc.value.status is PdfStatus.UNSUPPORTED_CONTENT
    # UTF-8 of the same text is read as before.
    g = tmp_path / f"utf8.{declared}"
    g.write_bytes(CP1252_SAMPLES[name].encode("utf-8"))
    as_utf8 = _run(document_extractor.extract_text(str(g), declared))
    assert as_utf8 == CP1252_SAMPLES[name] if declared == "txt" else CP1252_SAMPLES[name].split()[0] in as_utf8
    assert provider == []


@pytest.mark.usefixtures("cp1252_on")
def test_windows_1252_kill_switch(tmp_path, monkeypatch):
    text = CP1252_SAMPLES["french"]
    f = tmp_path / "legacy.txt"
    f.write_bytes(text.encode("cp1252"))
    assert _run(document_extractor.extract_text(str(f), "txt")) == text
    for off in (False, "true", 1, None):                         # only the real boolean True keeps it on
        monkeypatch.setattr(settings, "TEXT_LEGACY_CP1252_ENABLED", off, raising=False)
        assert _refused(f, "txt").status is PdfStatus.UNSUPPORTED_CONTENT
    monkeypatch.setattr(settings, "TEXT_LEGACY_CP1252_ENABLED", True, raising=False)
    # With it on, PDF content behind a legacy-encoded preamble is still refused.
    for blob in (b"line of text\n" * 900 + _text_pdf(tmp_path / "t.pdf", [WORDS]).read_bytes(),
                 b"caf\xe9 line\n" * 900 + _ascii_pdf_source()):
        g = tmp_path / "g.txt"
        g.write_bytes(blob)
        assert _refused(g, "txt").status is PdfStatus.UNSUPPORTED_CONTENT


@pytest.mark.parametrize("encoding", ["utf-16", "utf-8"])
def test_pdf_behind_a_text_preamble_is_found_in_the_raw_bytes_whatever_the_encoding(tmp_path, encoding):
    """The syntax test runs on the bytes, so a byte-order mark cannot hide it."""
    preamble = ("ordinary report text. " * 400).encode(encoding)
    assert len(preamble) % 2 == 0
    for body in (_ascii_pdf_source(), _ascii_pdf_source() + b"\n"):
        f = tmp_path / "wide.txt"
        f.write_bytes(preamble + body)
        assert _refused(f, "txt").status is PdfStatus.UNSUPPORTED_CONTENT
        assert _refused(f, "csv").status is PdfStatus.UNSUPPORTED_CONTENT


def test_unparseable_csv_is_refused_not_an_error(tmp_path):
    f = tmp_path / "wide.csv"
    f.write_text('a,b\n1,"' + "x" * 200_000 + "\n", encoding="utf-8")
    assert _refused(f, "csv").status is PdfStatus.UNSUPPORTED_CONTENT


def test_refusal_message_tells_the_user_how_to_fix_a_text_file():
    assert "UTF-8" in pdf_text.USER_MESSAGES[PdfStatus.UNSUPPORTED_CONTENT]


def test_only_a_file_that_begins_as_a_pdf_is_parsed_as_one(tmp_path):
    body = _text_pdf(tmp_path / "t.pdf", [WORDS]).read_bytes()
    for name, data, expected in (("a", body, True), ("b", b"\xef\xbb\xbf\r\n  " + body, True),
                                 ("c", b"The %PDF- marker starts a file.\n" + body, False),
                                 ("d", b"plain words " * 50, False)):
        f = tmp_path / name
        f.write_bytes(data)
        assert pdf_text.is_pdf_file(f) is expected, name


def test_self_test_runs_under_the_process_limits_of_a_real_parse(monkeypatch):
    seen = {}
    real_run = pdf_text.subprocess.run

    def _spy(argv, **kwargs):
        seen["argv"] = argv
        return real_run(argv, **kwargs)

    monkeypatch.setattr(pdf_text.subprocess, "run", _spy)
    assert pdf_text._worker_self_test() is None
    import json
    spec = json.loads(seen["argv"][-1])
    assert seen["argv"][-2] == "--self-test"
    assert spec["max_memory_mb"] == pdf_text.current_limits().max_memory_mb and spec["max_pages"] > 0
    src = (ROOT / "app" / "services" / "pdf_text_worker.py").read_text(encoding="utf-8")
    body = src[src.index("def self_test("):src.index("def _raw_emit(")]
    assert body.index("_apply_process_limits(") < body.index("import pypdf")


def test_text_file_over_the_size_limit_is_refused(tmp_path, monkeypatch):
    f = tmp_path / "big.txt"
    f.write_bytes(b"word " * 1000)
    monkeypatch.setattr(settings, "TEXT_MAX_FILE_BYTES", 1000, raising=False)
    error = _refused(f, "txt")
    assert (error.status, error.limit, error.http_status) == (PdfStatus.LIMIT_EXCEEDED, "file_size", 413)


def test_no_lossy_or_unfailing_text_decode_remains_in_the_document_services():
    for name in ("document_extractor.py", "document_processor.py", "doc_extract.py", "pdf_text.py"):
        src = (ROOT / "app" / "services" / name).read_text(encoding="utf-8")
        assert not re.search(r"latin-?1|iso-8859", src, flags=re.I), name
        assert not re.search(r"errors\s*=\s*[\"'](ignore|replace)[\"']", src), name
    engine = (ROOT / "app" / "services" / "ai_engine.py").read_text(encoding="utf-8")
    fallback = engine[engine.index("def _try_extract_text"):engine.index("def ", engine.index("def _try_extract_text") + 10)]
    assert "read_text_strict" in fallback and "errors=" not in fallback


# ── parser limits and the reader's own health ───────────────────────────────

def _pinned_pypdf() -> str:
    for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        match = re.match(r"pypdf==([0-9.]+)", line.strip())
        if match:
            return match.group(1)
    raise AssertionError("pypdf is not pinned in requirements.txt")


def test_every_requested_limit_is_applied_on_the_pinned_parser():
    """Runs the real child. A renamed or removed key fails here, not silently in service."""
    import json
    import subprocess

    import pypdf
    from app.services import pdf_text_worker

    assert pypdf.__version__ == _pinned_pypdf()
    done = subprocess.run([sys.executable, "-I", str(pdf_text._WORKER), "--self-test"],
                          capture_output=True, timeout=120, check=False)
    out = json.loads(done.stdout.decode("ascii"))
    wanted = pdf_text_worker.wanted_limits(25 * 1024 * 1024, 500)
    assert out["status"] == "self_test_ok" and out["missing"] == [] and out["pypdf"] == _pinned_pypdf()
    assert out["applied"] == wanted and len(wanted) == 17
    assert set(wanted) <= set(pypdf.Configuration.__dataclass_fields__)


@pytest.mark.parametrize("broken", ["no_overwrite", "no_reader", "unknown_key", "not_applied"])
def test_worker_refuses_to_parse_when_a_limit_cannot_be_applied(monkeypatch, broken):
    import pypdf
    from app.services import pdf_text_worker

    before = dataclasses.asdict(pypdf.get_configuration())
    try:
        if broken == "no_overwrite":
            monkeypatch.delattr(pypdf, "overwrite_configuration")
        elif broken == "no_reader":
            monkeypatch.delattr(pypdf, "get_configuration")
        elif broken == "unknown_key":
            fields = dict(pypdf.Configuration.__dataclass_fields__)
            fields.pop("stream_filters_maximum_length")
            monkeypatch.setattr(pypdf, "Configuration", types.SimpleNamespace(__dataclass_fields__=fields))
        else:
            monkeypatch.setattr(pypdf, "overwrite_configuration", lambda **kwargs: None)
        with pytest.raises(pdf_text_worker.LimitsUnavailable) as exc:
            pdf_text_worker._configure_pypdf(1024, 10)
        assert exc.value.missing
        if broken == "unknown_key":
            assert exc.value.missing == ["stream_filters_maximum_length"]
    finally:
        monkeypatch.undo()
        pypdf.overwrite_configuration(**before)


def _fake_worker(tmp_path, monkeypatch, self_test_stdout: bytes, parse_stdout: bytes = b""):
    fake = tmp_path / "worker.py"
    fake.write_text(
        "import sys\n"
        f"sys.stdout.buffer.write({self_test_stdout!r} if '--self-test' in sys.argv else {parse_stdout!r})\n",
        encoding="utf-8")
    monkeypatch.setattr(pdf_text, "_WORKER", fake)
    return fake


@pytest.mark.parametrize("self_test_stdout, reason", [
    (b"", "self_test_no_answer"),
    (b'{"status": "malformed"}', "self_test_failed"),
    (b'{"status": "self_test_ok", "missing": ["page_tree_maximum_depth"]}', "self_test_failed"),
    (b'{"status": "service_fault", "missing": ["page_tree_maximum_depth"]}', "parser_limits_unavailable"),
])
def test_broken_reader_is_a_service_fault_not_a_damaged_document(tmp_path, monkeypatch, caplog, self_test_stdout, reason):
    _fake_worker(tmp_path, monkeypatch, self_test_stdout,
                 parse_stdout=b'{"status": "text_extracted", "text": "must not be used"}')
    pdf = _text_pdf(tmp_path / "t.pdf", [WORDS])
    with caplog.at_level("ERROR", logger=pdf_text.logger.name):
        first = extract_pdf_text(pdf)
        second = extract_pdf_text(pdf)
    for result in (first, second):
        assert (result.status, result.text) == (PdfStatus.SERVICE_UNAVAILABLE, "")
    assert pdf_text._worker_self_test() == reason
    # Reported once, not once per upload.
    assert len([r for r in caplog.records if "NOT usable" in r.getMessage()]) == 1
    error = DocumentExtractionError(first.status)
    assert (error.http_status, error.code, error.transient, error.retry_after) == (
        503, "DOCUMENT_SERVICE_UNAVAILABLE", True, 60)


def test_limits_fault_during_a_parse_is_a_service_fault(tmp_path, monkeypatch, caplog):
    ok = b'{"status": "self_test_ok", "missing": []}'
    _fake_worker(tmp_path, monkeypatch, ok, parse_stdout=b'{"status": "service_fault", "missing": ["x"]}')
    pdf = _text_pdf(tmp_path / "t.pdf", [WORDS])
    with caplog.at_level("ERROR", logger=pdf_text.logger.name):
        result = extract_pdf_text(pdf)
        again = extract_pdf_text(pdf)
    assert (result.status, result.reason, result.text) == (PdfStatus.SERVICE_UNAVAILABLE, "parser_limits_unavailable", "")
    assert again.status is PdfStatus.SERVICE_UNAVAILABLE
    assert len([r for r in caplog.records if "NOT usable" in r.getMessage()]) == 1


def test_real_reader_passes_its_self_test_and_the_result_is_cached(monkeypatch):
    assert pdf_text._worker_self_test() is None
    assert pdf_text.worker_ready() is True
    monkeypatch.setattr(pdf_text, "_worker_self_test", lambda: (_ for _ in ()).throw(AssertionError("re-run")))
    assert pdf_text.worker_ready() is True


def test_failed_self_test_is_retried_after_the_retry_interval(tmp_path, monkeypatch):
    fake = _fake_worker(tmp_path, monkeypatch, b"")
    assert pdf_text.worker_ready() is False
    fake.write_text("import sys\nsys.stdout.buffer.write(b'{\"status\": \"self_test_ok\", \"missing\": []}')\n",
                    encoding="utf-8")
    assert pdf_text.worker_ready() is False                      # still inside the interval
    monkeypatch.setattr(pdf_text, "_READY_RETRY_SECONDS", 0.0)
    assert pdf_text.worker_ready() is True


# ── a mounted route, over HTTP ──────────────────────────────────────────────

class _FakeSession:
    """Stands in for the request's database session: records, stores nothing."""

    def __init__(self):
        self.added, self.commits = [], 0

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.commits += 1

    async def refresh(self, obj):
        import uuid
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()

    async def rollback(self):
        pass

    async def close(self):
        pass


@pytest.fixture
def http(tmp_path, monkeypatch, provider, ocr_off):
    """The real application with the real /api/process-file route. Storage is a
    temp directory, the session is a recorder, the model call is a recorder,
    and every way out of the host (sockets, both HTTP client libraries, the
    provider SDK module) fails the test if used."""
    import socket

    import httpx
    from fastapi.testclient import TestClient

    from app.api import routes
    from app.core.database import get_db
    from app.core.security import get_current_user
    from app.main import app

    state = types.SimpleNamespace(session=_FakeSession(), model_calls=[], outbound=[], provider=provider)

    def _outbound(name):
        def _blocked(*args, **kwargs):
            state.outbound.append(name)
            raise AssertionError(f"outbound call attempted: {name}")
        return _blocked

    async def _outbound_async(*args, **kwargs):
        state.outbound.append("httpx-async")
        raise AssertionError("outbound call attempted: httpx-async")

    # Name resolution precedes any connection to a provider host. (Patching
    # socket.connect itself would break the event loop's own local socket pair.)
    monkeypatch.setattr(socket, "getaddrinfo", _outbound("socket.getaddrinfo"))
    monkeypatch.setattr(socket, "create_connection", _outbound("socket.create_connection"))
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _outbound("httpx"))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _outbound_async)
    try:
        import requests.adapters
        monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", _outbound("requests"))
    except ImportError:
        pass

    (tmp_path / "uploads" / "documents").mkdir(parents=True)
    monkeypatch.setattr(routes, "UPLOAD_DIR", tmp_path / "uploads")

    async def _scan(db, user, request, content, filename, ext, resource_type):
        return "0" * 64

    monkeypatch.setattr(routes, "_scan_upload_or_reject", _scan)

    async def _model(**kwargs):
        state.model_calls.append(kwargs)
        return {"summary": "stub", "confidence": 0.5, "_meta": {"model_used": "stub", "processing_time_ms": 1}}

    monkeypatch.setattr(ai_engine, "process_document", _model)

    async def _db():
        yield state.session

    import uuid
    user = types.SimpleNamespace(id=uuid.uuid4(), email="tester@example.invalid", role="admin",
                                 tenant_id="default", is_active=True, plan="enterprise")
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user] = lambda: user
    try:
        state.client = TestClient(app, raise_server_exceptions=False)
        yield state
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)


def _post(state, name, data, content_type="application/octet-stream"):
    return state.client.post("/api/process-file", files={"file": (name, data, content_type)})


def _document(state):
    from app.models.database import Document
    return [o for o in state.session.added if isinstance(o, Document)][-1]


def test_http_text_pdf_is_read_locally_and_only_its_text_reaches_the_engine(http, tmp_path):
    response = _post(http, "report.pdf", _text_pdf(tmp_path / "t.pdf", [WORDS, WORDS]).read_bytes(), "application/pdf")
    assert response.status_code == 200, response.text
    assert len(http.model_calls) == 1
    sent = http.model_calls[0]["document_text"]
    assert WORDS[0] in sent and WORDS[-1] in sent and "%PDF" not in sent and "endobj" not in sent
    assert _document(http).status == "processed"
    assert http.outbound == [] and http.provider == []


@pytest.mark.parametrize("case, name, code, status", [
    ("scan", "scan.pdf", "DOCUMENT_NO_EXTRACTABLE_TEXT", 400),
    ("encrypted", "locked.pdf", "DOCUMENT_ENCRYPTED", 422),
    ("damaged", "broken.pdf", "DOCUMENT_MALFORMED", 422),
    ("preamble_then_pdf", "notes.txt", "DOCUMENT_UNSUPPORTED_CONTENT", 422),
    ("binary_txt", "blob.txt", "DOCUMENT_UNSUPPORTED_CONTENT", 422),
    ("binary_csv", "blob.csv", "DOCUMENT_UNSUPPORTED_CONTENT", 422),
])
def test_http_refused_uploads_get_a_typed_answer_and_nothing_leaves_the_host(http, tmp_path, case, name, code, status):
    if case == "scan":
        data = _image_only_pdf(tmp_path / "s.pdf").read_bytes()
    elif case == "encrypted":
        data = _encrypted_pdf(tmp_path / "e.pdf", _text_pdf(tmp_path / "t.pdf", [WORDS]), "user-secret").read_bytes()
    elif case == "damaged":
        data = b"%PDF-1.4\n" + b"not a real body " * 200
    elif case == "image":
        from PIL import Image
        buffer = io.BytesIO()
        Image.new("RGB", (40, 40), (10, 20, 30)).save(buffer, format="PNG")
        data = buffer.getvalue()
    elif case == "preamble_then_pdf":
        data = b"An ordinary line of text.\n" * 400 + _text_pdf(tmp_path / "t.pdf", [WORDS]).read_bytes()
    else:
        data = b"col_a,col_b\n" * 900 + bytes(range(1, 256)) * 40
    response = _post(http, name, data)
    body = response.json()
    assert response.status_code == status, response.text
    assert body["code"] == code and body["request_id"] and len(body["error"]) > 30
    assert not re.search(r"[A-Za-z]:\\|uploads|Traceback|pypdf", body["error"])
    assert http.model_calls == [] and http.outbound == [] and http.provider == []
    assert _document(http).status == "failed"


@pytest.mark.parametrize("status, code, retry_after", [
    (PdfStatus.READER_BUSY, "DOCUMENT_READER_BUSY", "5"),
    (PdfStatus.SERVICE_UNAVAILABLE, "DOCUMENT_SERVICE_UNAVAILABLE", "60"),
])
def test_http_transient_reader_condition_is_retryable_and_does_not_fail_the_document(
        http, tmp_path, monkeypatch, status, code, retry_after):
    monkeypatch.setattr(pdf_text, "worker_ready", lambda: True)
    monkeypatch.setattr(pdf_text, "_run_worker", lambda path, limits: pdf_text.PdfResult(status))
    response = _post(http, "report.pdf", _text_pdf(tmp_path / "t.pdf", [WORDS]).read_bytes(), "application/pdf")
    body = response.json()
    assert response.status_code == 503
    assert body["code"] == code and body["error"] == pdf_text.USER_MESSAGES[status] and body["request_id"]
    assert "internal error" not in body["error"].lower()
    assert response.headers["retry-after"] == retry_after
    assert body["retry_after_seconds"] == int(retry_after)
    assert body["document_id"] == str(_document(http).id)       # retry through generate, not a second upload
    assert _document(http).status == "uploaded"                  # not "failed": nothing is wrong with the file
    assert http.model_calls == [] and http.outbound == [] and http.provider == []


# ── one source of truth for size limits: upload refuses what processing refuses ──

@pytest.mark.parametrize("file_type, head, group, setting", [
    ("pdf", b"%PDF-1.4", "pdf", "PDF_MAX_FILE_BYTES"),
    (".txt", b"%PDF-1.4", "pdf", "PDF_MAX_FILE_BYTES"),          # content decides, as in processing
    ("txt", b"words", "text", "TEXT_MAX_FILE_BYTES"),
    ("csv", b"a,b", "text", "TEXT_MAX_FILE_BYTES"),
    ("docx", b"PK", "office", "DOCUMENT_MAX_UPLOAD_BYTES"),
    ("xlsx", b"PK", "office", "DOCUMENT_MAX_UPLOAD_BYTES"),
    ("png", b"\x89PNG", "image", "DOCUMENT_MAX_UPLOAD_BYTES"),
    ("mp3", b"ID3", "other", "DOCUMENT_MAX_UPLOAD_BYTES"),
])
def test_upload_size_limit_per_type_comes_from_the_processing_settings(monkeypatch, file_type, head, group, setting):
    from app.core.config import Settings

    assert Settings.model_fields["DOCUMENT_MAX_UPLOAD_BYTES"].default == 50 * 1024 * 1024      # value unchanged
    assert Settings.model_fields["PDF_MAX_FILE_BYTES"].default == 25 * 1024 * 1024
    assert Settings.model_fields["TEXT_MAX_FILE_BYTES"].default == 25 * 1024 * 1024
    monkeypatch.setattr(settings, setting, 1000, raising=False)
    assert pdf_text.check_upload_size(file_type, 1000, head) == group
    with pytest.raises(DocumentExtractionError) as exc:
        pdf_text.check_upload_size(file_type, 1001, head)
    error = exc.value
    assert (error.status, error.limit, error.http_status, error.code) == (
        PdfStatus.LIMIT_EXCEEDED, "file_size", 413, "DOCUMENT_LIMIT_EXCEEDED")
    assert error.details() == {"limit": "file_size", "limit_value": 1000, "limit_unit": "bytes",
                               "file_type_group": group}


def test_a_type_limit_never_exceeds_the_general_upload_limit(monkeypatch):
    monkeypatch.setattr(settings, "DOCUMENT_MAX_UPLOAD_BYTES", 500, raising=False)
    assert pdf_text.max_bytes_for("pdf") == pdf_text.max_bytes_for("text") == pdf_text.max_bytes_for("image") == 500


def test_no_second_copy_of_the_upload_limit_in_the_routes():
    src = (ROOT / "app" / "api" / "routes.py").read_text(encoding="utf-8")
    upload_part = src[src.index("# PROCESS FILE ENDPOINT"):src.index("# OUTPUT ENDPOINTS")]
    assert "50 * 1024 * 1024" not in upload_part.replace(
        upload_part[upload_part.index("# AUDIO"):upload_part.index("# DOCUMENT ENDPOINTS")]
        if "# AUDIO" in upload_part else "", "")
    assert upload_part.count("check_upload_size(ext, len(content), content[:1024])") == 2
    assert "File too large (max 50MB)" not in src
    assert 'max_size=max_bytes_for("other")' in src


def _fake_execute(state):
    async def _execute(*args, **kwargs):
        return types.SimpleNamespace(scalar_one_or_none=lambda: state.lookup,
                                     scalars=lambda: types.SimpleNamespace(all=lambda: []))
    return _execute


@pytest.fixture
def http2(http, monkeypatch):
    """`http`, plus a session that can answer a document lookup and give rows a timestamp."""
    import datetime
    import uuid

    http.lookup = None
    http.session.execute = _fake_execute(http)

    async def _refresh(obj):
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        if getattr(obj, "created_at", None) is None:
            obj.created_at = datetime.datetime(2026, 1, 1)

    http.session.refresh = _refresh
    return http


def _stored_files(tmp_path):
    return sorted(p.name for p in (tmp_path / "uploads" / "documents").iterdir())


def _documents(state):
    from app.models.database import Document
    return [o for o in state.session.added if isinstance(o, Document)]


@pytest.mark.parametrize("endpoint", ["/api/process-file", "/api/documents/upload"])
@pytest.mark.parametrize("name, setting, group", [
    ("big.pdf", "PDF_MAX_FILE_BYTES", "pdf"),
    ("big.txt", "TEXT_MAX_FILE_BYTES", "text"),
    ("big.docx", "DOCUMENT_MAX_UPLOAD_BYTES", "office"),
])
def test_http_oversize_file_is_refused_at_upload_with_the_processing_answer(
        http2, tmp_path, monkeypatch, endpoint, name, setting, group):
    data = _text_pdf(tmp_path / "t.pdf", [WORDS]).read_bytes() if group == "pdf" else b"plain words here\n" * 200
    monkeypatch.setattr(settings, setting, len(data) - 1, raising=False)
    response = http2.client.post(endpoint, files={"file": (name, data, "application/octet-stream")})
    body = response.json()
    assert response.status_code == 413, response.text
    assert body["code"] == "DOCUMENT_LIMIT_EXCEEDED"
    assert body["error"] == (pdf_text.USER_MESSAGES[PdfStatus.LIMIT_EXCEEDED] if group == "pdf"
                             else pdf_text.FILE_LIMIT_MESSAGE)
    assert ("PDF" in body["error"]) is (group == "pdf")
    assert (body["limit"], body["limit_value"], body["limit_unit"], body["file_type_group"]) == (
        "file_size", len(data) - 1, "bytes", group)
    assert "retry_after_seconds" not in body and "document_id" not in body
    # Refused before anything is stored.
    assert _documents(http2) == [] and _stored_files(tmp_path) == []
    assert http2.model_calls == [] and http2.outbound == []
    if group == "pdf":
        # Processing gives the same code, sentence and limit for the same file.
        on_disk = tmp_path / "same.pdf"
        on_disk.write_bytes(data)
        with pytest.raises(DocumentExtractionError) as exc:
            _run(document_extractor.extract_text(str(on_disk), "pdf"))
        assert exc.value.code == body["code"] and exc.value.user_message == body["error"]
        assert exc.value.details() == {k: body[k] for k in ("limit", "limit_value", "limit_unit", "file_type_group")}


def test_http_file_within_its_limit_is_accepted_at_upload(http2, tmp_path):
    data = _text_pdf(tmp_path / "t.pdf", [WORDS]).read_bytes()
    response = http2.client.post("/api/documents/upload", files={"file": ("ok.pdf", data, "application/pdf")})
    assert response.status_code == 201, response.text
    assert response.json()["status"] == "uploaded" and len(_stored_files(tmp_path)) == 1


def test_http_page_limit_is_a_processing_time_refusal_with_the_limit_in_the_body(http2, tmp_path, monkeypatch):
    """The page count is only known once the file is parsed, so upload accepts
    it and processing refuses it, with a clear status and the limit."""
    monkeypatch.setattr(settings, "PDF_MAX_PAGES", 2, raising=False)
    data = _text_pdf(tmp_path / "t.pdf", [WORDS, WORDS, WORDS]).read_bytes()
    uploaded = http2.client.post("/api/documents/upload", files={"file": ("long.pdf", data, "application/pdf")})
    assert uploaded.status_code == 201
    http2.lookup = _documents(http2)[-1]
    response = http2.client.post(f"/api/outputs/generate/{http2.lookup.id}")
    body = response.json()
    assert response.status_code == 413
    assert (body["code"], body["limit"], body["limit_value"], body["limit_unit"]) == (
        "DOCUMENT_LIMIT_EXCEEDED", "pages", 2, "pages")
    assert "retry_after_seconds" not in body
    assert http2.model_calls == []


def test_http_image_is_refused_by_process_file_before_storing_and_stored_by_upload(http2, tmp_path):
    from PIL import Image
    buffer = io.BytesIO()
    Image.new("RGB", (40, 40), (10, 20, 30)).save(buffer, format="PNG")
    refused = _post(http2, "photo.png", buffer.getvalue())
    assert (refused.status_code, refused.json()["code"]) == (422, "DOCUMENT_OCR_DISABLED")
    assert _documents(http2) == [] and _stored_files(tmp_path) == []
    stored = http2.client.post("/api/documents/upload", files={"file": ("photo.png", buffer.getvalue(), "image/png")})
    assert stored.status_code == 201 and len(_stored_files(tmp_path)) == 1          # storage endpoint: kept
    assert http2.provider == [] and http2.outbound == []


# ── per-user cap on parses in flight ────────────────────────────────────────

def _slow_worker(tmp_path, monkeypatch, seconds=1.5, body='{"status": "text_extracted", "text": "alpha beta gamma delta epsilon zeta", "pages": 1, "pages_read": 1}'):
    fake = tmp_path / "slow.py"
    fake.write_text(f"import sys, time\ntime.sleep({seconds})\nsys.stdout.buffer.write({body.encode()!r})\n",
                    encoding="utf-8")
    monkeypatch.setattr(pdf_text, "_WORKER", fake)
    monkeypatch.setattr(pdf_text, "worker_ready", lambda: True)


def _in_threads(calls):
    import threading
    import time

    results = [None] * len(calls)
    took = [0.0] * len(calls)

    def _go(i, fn):
        started = time.monotonic()
        results[i] = fn()
        took[i] = time.monotonic() - started

    threads = []
    for i, fn in enumerate(calls):
        thread = threading.Thread(target=_go, args=(i, fn))
        thread.start()
        threads.append(thread)
        time.sleep(0.3)                                           # the first call is in flight before the next starts
    for thread in threads:
        thread.join(30)
    return results, took


def test_per_user_cap_default_is_one():
    from app.core.config import Settings

    assert Settings.model_fields["PDF_MAX_CONCURRENT_PER_USER"].default == 1
    assert Settings.model_fields["PDF_MAX_CONCURRENT"].default == 2
    assert pdf_text._per_user_cap() == 1


def test_one_user_two_uploads_second_is_refused_at_once_and_first_completes(tmp_path, monkeypatch):
    _slow_worker(tmp_path, monkeypatch)
    pdf = _text_pdf(tmp_path / "t.pdf", [WORDS])
    results, took = _in_threads([lambda: extract_pdf_text(pdf, user_key="user-a"),
                                 lambda: extract_pdf_text(pdf, user_key="user-a")])
    assert results[0].status is PdfStatus.TEXT_EXTRACTED
    assert (results[1].status, results[1].text) == (PdfStatus.USER_BUSY, "")
    assert took[1] < 0.5                                          # immediate: no queue, no slot wait
    error = DocumentExtractionError(results[1].status)
    assert (error.http_status, error.code, error.transient, error.retry_after) == (429, "DOCUMENT_USER_BUSY", True, 5)
    assert pdf_text._user_inflight == {}


def test_two_users_are_read_side_by_side_and_one_user_cannot_hold_both_slots(tmp_path, monkeypatch):
    _slow_worker(tmp_path, monkeypatch)
    pdf = _text_pdf(tmp_path / "t.pdf", [WORDS])
    results, took = _in_threads([lambda: extract_pdf_text(pdf, user_key="user-a"),
                                 lambda: extract_pdf_text(pdf, user_key="user-a"),     # would be the second slot
                                 lambda: extract_pdf_text(pdf, user_key="user-b")])
    assert [r.status for r in results] == [PdfStatus.TEXT_EXTRACTED, PdfStatus.USER_BUSY, PdfStatus.TEXT_EXTRACTED]
    assert took[2] < 3.0                                          # user-b did not wait behind user-a
    assert pdf_text._user_inflight == {}


def test_cap_is_configurable(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "PDF_MAX_CONCURRENT_PER_USER", 2, raising=False)
    _slow_worker(tmp_path, monkeypatch, seconds=1.0)
    pdf = _text_pdf(tmp_path / "t.pdf", [WORDS])
    results, _ = _in_threads([lambda: extract_pdf_text(pdf, user_key="user-a")] * 2)
    assert [r.status for r in results] == [PdfStatus.TEXT_EXTRACTED] * 2
    for bad in (0, -1, "x", None):                                 # an unusable value falls back to 1, never to "no cap"
        monkeypatch.setattr(settings, "PDF_MAX_CONCURRENT_PER_USER", bad, raising=False)
        assert pdf_text._per_user_cap() == 1


def test_calls_without_a_user_share_one_capped_key(tmp_path, monkeypatch):
    """No key is not an exemption."""
    _slow_worker(tmp_path, monkeypatch, seconds=1.0)
    pdf = _text_pdf(tmp_path / "t.pdf", [WORDS])
    results, _ = _in_threads([lambda: extract_pdf_text(pdf), lambda: extract_pdf_text(pdf, user_key=None)])
    assert [r.status for r in results] == [PdfStatus.TEXT_EXTRACTED, PdfStatus.USER_BUSY]


@pytest.mark.parametrize("how", ["parser_error", "timeout", "unexpected_exception", "start_failure"])
def test_user_slot_is_released_on_error_and_timeout(tmp_path, monkeypatch, how):
    pdf = _text_pdf(tmp_path / "t.pdf", [WORDS])
    monkeypatch.setattr(pdf_text, "worker_ready", lambda: True)
    if how == "parser_error":
        fake = tmp_path / "boom.py"
        fake.write_text("raise SystemExit(3)\n", encoding="utf-8")
        monkeypatch.setattr(pdf_text, "_WORKER", fake)
        first = extract_pdf_text(pdf, user_key="user-a")
        assert first.status is PdfStatus.MALFORMED
    elif how == "timeout":
        fake = tmp_path / "hang.py"
        fake.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
        monkeypatch.setattr(pdf_text, "_WORKER", fake)
        first = extract_pdf_text(pdf, _limits(max_seconds=0.4), user_key="user-a")
        assert (first.status, first.limit) == (PdfStatus.LIMIT_EXCEEDED, "time")
    elif how == "unexpected_exception":
        monkeypatch.setattr(pdf_text, "_run_worker", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
        first = extract_pdf_text(pdf, user_key="user-a")
        assert (first.status, first.reason) == (PdfStatus.MALFORMED, "internal_error")
    else:
        monkeypatch.setattr(pdf_text.subprocess, "Popen", lambda *a, **k: (_ for _ in ()).throw(OSError("no exec")))
        first = extract_pdf_text(pdf, user_key="user-a")
        assert first.status is PdfStatus.SERVICE_UNAVAILABLE
    assert pdf_text._user_inflight == {}
    monkeypatch.undo()
    assert extract_pdf_text(pdf, user_key="user-a").status is PdfStatus.TEXT_EXTRACTED      # not locked out


def test_refusals_before_the_parser_do_not_take_a_user_slot(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(pdf_text, "_user_enter", lambda key: seen.append(key) or True)
    bad = tmp_path / "x.pdf"
    bad.write_bytes(b"not a pdf at all")
    assert extract_pdf_text(bad, user_key="user-a").status is PdfStatus.MALFORMED
    assert seen == []


def test_every_route_passes_the_requesting_user_to_the_reader():
    for relative, expected in (("app/api/routes.py", 2), ("app/api/wow_routes.py", 2),
                               ("app/api/healthcare_claims_routes.py", 1)):
        src = (ROOT / relative).read_text(encoding="utf-8")
        assert src.count("user_key=str(user.id))") == expected == src.count("await extract_text("), relative


def test_http_user_at_the_cap_gets_429_with_retry_fields_and_the_document_is_kept(http2, tmp_path, monkeypatch):
    monkeypatch.setattr(pdf_text, "worker_ready", lambda: True)
    monkeypatch.setattr(pdf_text, "_user_enter", lambda key: False)
    response = _post(http2, "report.pdf", _text_pdf(tmp_path / "t.pdf", [WORDS]).read_bytes(), "application/pdf")
    body = response.json()
    assert response.status_code == 429
    assert body["code"] == "DOCUMENT_USER_BUSY" and body["error"] == pdf_text.USER_MESSAGES[PdfStatus.USER_BUSY]
    assert body["retry_after_seconds"] == 5 and response.headers["retry-after"] == "5"
    assert body["document_id"] == str(_document(http2).id) and _document(http2).status == "uploaded"
    assert http2.model_calls == []


# ── the retry path: process the stored document again, store nothing new ────

@pytest.mark.parametrize("status", [PdfStatus.READER_BUSY, PdfStatus.SERVICE_UNAVAILABLE, PdfStatus.USER_BUSY])
def test_http_retry_by_document_id_reads_the_stored_file_and_stores_nothing_new(http2, tmp_path, monkeypatch, status):
    from app.models.database import Output

    data = _text_pdf(tmp_path / "t.pdf", [WORDS, WORDS]).read_bytes()
    monkeypatch.setattr(pdf_text, "worker_ready", lambda: True)
    with monkeypatch.context() as busy:
        busy.setattr(pdf_text, "_run_worker", lambda path, limits: pdf_text.PdfResult(status))
        if status is PdfStatus.USER_BUSY:
            busy.setattr(pdf_text, "_user_enter", lambda key: False)
        first = _post(http2, "report.pdf", data, "application/pdf")
    assert first.status_code in (429, 503)
    document_id = first.json()["document_id"]
    assert len(_documents(http2)) == 1 and len(_stored_files(tmp_path)) == 1

    http2.lookup = _documents(http2)[0]
    retry = http2.client.post(f"/api/outputs/generate/{document_id}", params={"action_type": "summary"})
    assert retry.status_code == 201, retry.text
    assert retry.json()["document_id"] == document_id
    assert len(_documents(http2)) == 1 and len(_stored_files(tmp_path)) == 1        # no second row, no second file
    assert len([o for o in http2.session.added if isinstance(o, Output)]) == 1
    assert http2.lookup.status == "processed"
    sent = http2.model_calls[0]["document_text"]
    assert WORDS[0] in sent and "%PDF" not in sent
    assert http2.outbound == [] and http2.provider == []


def test_http_retry_route_answers_a_retryable_code_the_same_way(http2, tmp_path, monkeypatch):
    data = _text_pdf(tmp_path / "t.pdf", [WORDS]).read_bytes()
    assert http2.client.post("/api/documents/upload", files={"file": ("r.pdf", data, "application/pdf")}).status_code == 201
    http2.lookup = _documents(http2)[0]
    monkeypatch.setattr(pdf_text, "worker_ready", lambda: True)
    monkeypatch.setattr(pdf_text, "_run_worker", lambda path, limits: pdf_text.PdfResult(PdfStatus.READER_BUSY))
    response = http2.client.post(f"/api/outputs/generate/{http2.lookup.id}")
    body = response.json()
    assert (response.status_code, body["code"], body["retry_after_seconds"]) == (503, "DOCUMENT_READER_BUSY", 5)
    assert body["document_id"] == str(http2.lookup.id) and http2.lookup.status == "uploaded"


# ── the external-OCR switch: remaining cases from the review ────────────────

@pytest.mark.parametrize("value, expected", [
    ("true", True), ("True", True), ("1", True), ("yes", True), ("on", True),
    ("false", False), ("False", False), ("0", False), ("no", False), ("off", False),
])
def test_switch_parses_environment_strings(monkeypatch, value, expected):
    from app.core.config import Settings

    monkeypatch.setenv("DOCUMENT_EXTERNAL_OCR_ENABLED", value)
    loaded = Settings()
    assert loaded.DOCUMENT_EXTERNAL_OCR_ENABLED is expected
    monkeypatch.setattr(pdf_text, "_settings_for_test", loaded, raising=False)
    monkeypatch.setattr("app.core.config.settings", loaded)
    assert pdf_text.external_ocr_enabled() is expected


@pytest.mark.parametrize("value", ["maybe", "enabled", "2", "tru"])
def test_switch_rejects_an_unclear_environment_value_instead_of_guessing(monkeypatch, value):
    from pydantic import ValidationError
    from app.core.config import Settings

    monkeypatch.setenv("DOCUMENT_EXTERNAL_OCR_ENABLED", value)
    with pytest.raises(ValidationError):
        Settings()


def test_switch_is_off_when_unset_or_misnamed(monkeypatch):
    from app.core.config import Settings

    monkeypatch.delenv("DOCUMENT_EXTERNAL_OCR_ENABLED", raising=False)
    monkeypatch.setenv("DOCUMENT_EXTERNAL_OCR", "true")
    monkeypatch.setenv("EXTERNAL_OCR_ENABLED", "true")
    assert Settings().DOCUMENT_EXTERNAL_OCR_ENABLED is False


def test_make_transfer_audit_writes_and_commits_an_event_without_name_or_content(monkeypatch):
    import uuid

    from app.services import audit

    events, order = [], []

    async def _log(db, **kwargs):
        order.append("log")
        events.append(kwargs)

    class _Db:
        async def commit(self):
            order.append("commit")

    monkeypatch.setattr(audit, "log_audit_event", _log)
    user = types.SimpleNamespace(id=uuid.uuid4(), email="tester@example.invalid")
    doc = types.SimpleNamespace(id=uuid.uuid4(), filename="very-private-name.pdf")
    hook = document_extractor.make_transfer_audit(_Db(), user, doc)
    _run(hook(kind="pdf", size_bytes=1234, sha256="a" * 64))
    assert order == ["log", "commit"]                             # durable before the caller sends anything
    event = events[0]
    assert event["action"] == "document.external_ocr_transfer" and event["user"] is user
    assert event["resource_type"] == "document" and event["resource_id"] == str(doc.id)
    assert event["details"]["kind"] == "pdf" and event["details"]["bytes"] == 1234
    assert event["details"]["sha256"] == "a" * 64 and event["details"]["masked"] is False
    assert "very-private-name" not in repr(event)


def test_make_transfer_audit_failure_propagates(monkeypatch):
    from app.services import audit

    async def _log(db, **kwargs):
        raise RuntimeError("audit store unavailable")

    monkeypatch.setattr(audit, "log_audit_event", _log)
    hook = document_extractor.make_transfer_audit(object(), object(), types.SimpleNamespace(id="d"))
    with pytest.raises(RuntimeError):
        _run(hook(kind="image", size_bytes=1, sha256="b" * 64))


def _short_text_pdf(path):
    return _text_pdf(path, [WORDS[:12]])                           # a real text layer, under 50 words


def test_short_text_pdf_switch_off_is_returned_as_is_and_nothing_is_sent(tmp_path, provider, ocr_off):
    async def _hook(**kwargs):
        raise AssertionError("no transfer may be attempted with the switch off")

    text = _run(document_extractor.extract_text(str(_short_text_pdf(tmp_path / "s.pdf")), "pdf", transfer_audit=_hook))
    assert WORDS[0] in text and provider == []


def test_short_text_pdf_switch_on_without_hook_sends_nothing(tmp_path, provider, ocr_on):
    text = _run(document_extractor.extract_text(str(_short_text_pdf(tmp_path / "s.pdf")), "pdf"))
    assert WORDS[0] in text and provider == []


def test_short_text_pdf_switch_on_requires_the_audit_before_the_transfer(tmp_path, provider, ocr_on):
    pdf = _short_text_pdf(tmp_path / "s.pdf")
    audited = []

    async def _hook(**kwargs):
        assert provider == [], "audit event must be written before the provider is contacted"
        audited.append(kwargs)

    text = _run(document_extractor.extract_text(str(pdf), "pdf", transfer_audit=_hook))
    assert len(audited) == 1 and audited[0]["kind"] == "pdf" and audited[0]["size_bytes"] == pdf.stat().st_size
    assert [c[0] for c in provider] == ["client", "create"]
    assert text.startswith("stub ocr text")


def test_short_text_pdf_switch_on_audit_failure_keeps_the_local_text_and_sends_nothing(tmp_path, provider, ocr_on):
    async def _hook(**kwargs):
        raise DocumentExtractionError(PdfStatus.OCR_DISABLED)

    text = _run(document_extractor.extract_text(str(_short_text_pdf(tmp_path / "s.pdf")), "pdf", transfer_audit=_hook))
    assert WORDS[0] in text and provider == []


# ── blocking work stays off the event loop ──────────────────────────────────

async def _ticks_while(make_coro, interval=0.02):
    """Run a coroutine while a ticker counts how often the loop gets a turn."""
    ticks = 0
    done = asyncio.Event()

    async def _ticker():
        nonlocal ticks
        while not done.is_set():
            await asyncio.sleep(interval)
            ticks += 1

    ticker = asyncio.ensure_future(_ticker())
    try:
        result = await make_coro()
    finally:
        done.set()
        await ticker
    return result, ticks


@pytest.mark.parametrize("declared, reader", [("txt", "_read_txt"), ("csv", "_read_csv")])
def test_text_and_csv_reads_do_not_block_the_event_loop(tmp_path, monkeypatch, declared, reader):
    import threading
    import time

    f = tmp_path / f"a.{declared}"
    f.write_bytes(b"id,name\n1,plain words here\n")
    real = getattr(document_extractor, reader)
    where = {}

    def _slow(path):
        where["thread"] = threading.get_ident()
        time.sleep(0.6)                                           # stands in for a large file's decode
        return real(path)

    monkeypatch.setattr(document_extractor, reader, _slow)

    async def _main():
        where["loop"] = threading.get_ident()
        return await _ticks_while(lambda: document_extractor.extract_text(str(f), declared))

    text, ticks = _run(_main())
    assert "plain words here" in text
    assert where["thread"] != where["loop"]                       # read ran in a worker thread
    assert ticks >= 10                                            # the loop kept serving during the 0.6 s read


@pytest.mark.usefixtures("cp1252_on")
def test_large_legacy_text_read_leaves_the_loop_responsive(tmp_path):
    """A real multi-megabyte Windows-1252 file: the per-byte checks run in a
    worker thread, so the loop is never held for the length of the read."""
    import time

    line = "Le résumé du département a été reçu à Noël.\n".encode("cp1252")
    f = tmp_path / "big.txt"
    f.write_bytes(line * (3 * 1024 * 1024 // len(line)))

    async def _main():
        gaps, last, stop = [], time.monotonic(), asyncio.Event()

        async def _ticker():
            nonlocal last
            while not stop.is_set():
                await asyncio.sleep(0.01)
                now = time.monotonic()
                gaps.append(now - last)
                last = now

        ticker = asyncio.ensure_future(_ticker())
        started = time.monotonic()
        text = await document_extractor.extract_text(str(f), "txt")
        took = time.monotonic() - started
        stop.set()
        await ticker
        return text, took, gaps

    text, took, gaps = _run(_main())
    assert text.startswith("Le résumé")
    assert len(gaps) >= 3
    # On the loop this read would be one gap as long as the whole read.
    assert max(gaps) < max(0.25, took * 0.5), (max(gaps), took)


def test_docx_bytes_are_read_by_doc_extract(tmp_path):
    docx = pytest.importorskip("docx")

    document = docx.Document()
    document.add_paragraph("First paragraph of the synthetic document.")
    document.add_paragraph("")
    table = document.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text = "left cell"
    table.rows[0].cells[1].text = "right cell"
    buffer = io.BytesIO()
    document.save(buffer)
    text = doc_extract.extract_text(buffer.getvalue(), "Report.DOCX")
    assert text == "First paragraph of the synthetic document.\nleft cell | right cell"
    assert doc_extract.extract_text_from_docx(buffer.getvalue()) == text


def test_doc_extract_refers_to_no_undefined_name():
    """Every function doc_extract.extract_text dispatches to exists in the module."""
    tree = ast.parse((ROOT / "app" / "services" / "doc_extract.py").read_text(encoding="utf-8"))
    defined = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
    dispatcher = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "extract_text")
    called = {n.func.id for n in ast.walk(dispatcher) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    module_level = {name for name in called if name.startswith(("extract_", "_decode"))}
    assert module_level and module_level <= defined, module_level - defined


def test_ai_engine_extraction_runs_off_the_loop_and_carries_the_user(tmp_path, monkeypatch):
    import threading
    import time

    pdf = _text_pdf(tmp_path / "t.pdf", [WORDS])
    seen = {}

    def _slow_extract(file_path, user_key=None):
        seen.update(thread=threading.get_ident(), user_key=user_key, path=file_path)
        time.sleep(0.6)
        return {"text": " ".join(WORDS), "method": "text_extraction", "pages": 1, "word_count": len(WORDS)}

    monkeypatch.setattr(document_processor, "extract_text", _slow_extract)

    def _mask(text):
        seen["masked"] = text
        raise RuntimeError("stop after extraction")

    monkeypatch.setattr(ai_engine, "mask_pii", _mask)

    async def _main():
        seen["loop"] = threading.get_ident()

        async def _call():
            try:
                return await ai_engine.process_document(document_text="", action_type="summary",
                                                        user_id="user-42", file_path=str(pdf))
            except Exception:  # noqa: BLE001 - only the extraction step matters here
                return None

        return await _ticks_while(_call)

    _, ticks = _run(_main())
    assert seen["path"] == str(pdf) and seen["user_key"] == "user-42"
    assert seen["thread"] != seen["loop"] and ticks >= 10
    assert WORDS[0] in seen["masked"]


def test_ai_engine_and_processor_pass_the_user_key_down_to_the_reader(tmp_path, monkeypatch):
    keys = []
    real = pdf_text.extract_pdf_text

    def _spy(path, limits=None, *, user_key=None):
        keys.append(user_key)
        return real(path, limits, user_key=user_key)

    monkeypatch.setattr(document_processor, "extract_pdf_text", _spy)
    pdf = _text_pdf(tmp_path / "t.pdf", [WORDS])
    assert WORDS[0] in ai_engine._try_extract_text(str(pdf), "user-7")
    disguised = tmp_path / "d.txt"
    disguised.write_bytes(pdf.read_bytes())
    assert document_processor.extract_text(str(disguised), "user-8")["status"] == "text_extracted"
    assert document_processor.extract_text(str(pdf))["status"] == "text_extracted"
    assert keys == ["user-7", "user-8", None]                     # None shares the capped "unattributed" key


def test_ensure_document_text_runs_off_the_loop_with_the_document_owner(tmp_path, monkeypatch):
    import threading
    import time

    pdf = _text_pdf(tmp_path / "t.pdf", [WORDS])
    seen = {}

    def _slow_extract(file_path, user_key=None):
        seen.update(thread=threading.get_ident(), user_key=user_key)
        time.sleep(0.6)
        return {"text": " ".join(WORDS), "method": "text_extraction", "pages": 1, "word_count": len(WORDS)}

    monkeypatch.setattr(document_processor, "extract_text", _slow_extract)
    document = types.SimpleNamespace(id="doc-1", user_id="owner-9", file_path=str(pdf), content="")

    async def _main():
        seen["loop"] = threading.get_ident()
        return await _ticks_while(lambda: document_processor.ensure_document_text(document))

    text, ticks = _run(_main())
    assert WORDS[0] in text
    assert seen["user_key"] == "owner-9" and seen["thread"] != seen["loop"] and ticks >= 10


def test_no_direct_blocking_extraction_call_remains_in_async_functions():
    for name, blocking in (("ai_engine.py", "_try_extract_text"), ("document_processor.py", "extract_text")):
        tree = ast.parse((ROOT / "app" / "services" / name).read_text(encoding="utf-8"))
        for func in (n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef)):
            direct = [c for c in ast.walk(func) if isinstance(c, ast.Call)
                      and isinstance(c.func, ast.Name) and c.func.id == blocking]
            assert direct == [], f"{name}:{func.name} calls {blocking} on the event loop"


# ── the binary-control character classes ────────────────────────────────────

def test_binary_control_classes_match_exactly_the_documented_code_points():
    """Every one of the 256 byte values, and the same code points as characters."""
    expected = set(range(0x00, 0x09)) | set(range(0x0E, 0x20)) | {0x7F}
    assert set(pdf_text.BINARY_CODE_POINTS) == expected and len(expected) == 28
    as_bytes = {v for v in range(256) if pdf_text._BINARY_BYTES.search(bytes([v]))}
    as_chars = {v for v in range(256) if pdf_text._BINARY_CHARS.search(chr(v))}
    assert as_bytes == expected
    assert as_chars == expected
    # The same code points, written out one by one, with no pattern involved.
    listed = {0, 1, 2, 3, 4, 5, 6, 7, 8, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30, 31, 127}
    assert listed == as_chars == as_bytes
    # Tab, LF, VT, FF, CR and everything printable stay acceptable.
    for allowed in (0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x20, 0x41, 0x7E, 0x80, 0xA0, 0xFF):
        assert allowed not in as_bytes
    assert not pdf_text._BINARY_CHARS.search("caf\u00e9 \u20ac \u2013 line\n\ttab\x0c")
    for pattern in (pdf_text._BINARY_BYTES.pattern, pdf_text._BINARY_CHARS.pattern):
        text = pattern.decode("ascii") if isinstance(pattern, bytes) else pattern
        assert text == r"[\x00-\x08\x0e-\x1f\x7f]"             # escapes, not raw control characters


# ── the PDF-object test: same answers as before, linear time ────────────────

# The pattern this replaced, kept here only to prove the answers did not change.
_PREVIOUS_OBJECT = re.compile(r"(?<![0-9A-Za-z])[0-9]+\s+[0-9]+\s+obj(?![A-Za-z])")
_PREVIOUS_OBJECT_BYTES = re.compile(rb"(?<![0-9A-Za-z])[0-9]+\s+[0-9]+\s+obj(?![A-Za-z])")

OBJECT_SAMPLES = [
    # positives
    "1 0 obj", "12 0 obj\n<< >>", "x\n1 0 obj", "(3 0 obj)", "1\t0\r\nobj", "1   0   obj", "0000000001 00000 obj",
    "%PDF-1.4\n1 0 obj\n<< >>\nendobj", "text. 7 0 obj<<", "1 0 obj1", "9 9 obj.", "a 1 0 obj", "é1 0 obj",
    "1 0 obj",                                            # Unicode white space counts in text
    # negatives
    "", "obj", "0 obj", "1 0 object", "1 0 objx", "a1 0 obj", "x1 0 obj", "Z9 3 obj", "1 0obj", "10obj", "1 obj",
    "1 0  ob j", "one 0 obj", "1 a obj", "1 0\nendobj", "Section 3 lists 4 objects.", "1 0 OBJ", "1.0 obj",
    "the 3 obj", "1 0 objective", "12 34 56", "0 0 0 0 0", "   ", "0" * 50, "1 0 ob",
]


def test_object_test_gives_the_same_answer_as_the_pattern_it_replaced(tmp_path):
    samples = list(OBJECT_SAMPLES)
    samples.append(_text_pdf(tmp_path / "t.pdf", [WORDS]).read_bytes().decode("latin-1"))
    samples.append(_ascii_pdf_source().decode("ascii"))
    samples.extend(CP1252_SAMPLES.values())
    samples.extend(blob.decode("latin-1") for blob in CP1252_NEGATIVES.values())
    samples.extend("ordinary words. " * 50 + s for s in OBJECT_SAMPLES)
    samples.extend(s + " trailing words" for s in OBJECT_SAMPLES)
    positives = 0
    for sample in samples:
        expected = bool(_PREVIOUS_OBJECT.search(sample))
        assert pdf_text._has_pdf_object(sample) is expected, sample[:60]
        positives += expected
        try:
            data = sample.encode("ascii")
        except UnicodeEncodeError:
            data = sample.encode("latin-1", "ignore")
        assert pdf_text._has_pdf_object(data) is bool(_PREVIOUS_OBJECT_BYTES.search(data)), sample[:60]
    assert positives >= 30 and positives < len(samples) - 30       # both answers are exercised


def test_object_test_answers_on_the_existing_positive_and_negative_files(tmp_path):
    source = _text_pdf(tmp_path / "t.pdf", [WORDS]).read_bytes()
    assert pdf_text._bytes_contain_pdf(source) and pdf_text.looks_like_pdf_source(source.decode("latin-1"))
    assert pdf_text._bytes_contain_pdf(_ascii_pdf_source())
    assert pdf_text._bytes_contain_pdf(b"An ordinary line of text.\n" * 4000 + _ascii_pdf_source())
    for text in ("Files in this format begin with the marker %PDF- followed by a version number. " * 5,
                 "Section 3 lists 4 objects. The %PDF- prefix is described in the annex. " * 5):
        assert not pdf_text.looks_like_pdf_source(text) and not pdf_text._bytes_contain_pdf(text.encode("ascii"))
    for sample in CP1252_SAMPLES.values():
        assert not pdf_text._bytes_contain_pdf(sample.encode("cp1252"))


PATHOLOGICAL = {
    "digits": lambda n: "0" * n,
    "space_then_digits": lambda n: " " + "0" * n,
    "digit_space_pairs": lambda n: "0 " * (n // 2),
    "digit_then_long_space_runs": lambda n: ("0" + " " * 999) * (n // 1000),
    "number_number_number": lambda n: ("12 34 56\n") * (n // 9),
    "number_space_number_space": lambda n: "1 2 " * (n // 4) + "ob",
    "almost_objects": lambda n: "a1 0 obj" * (n // 8),
    "half_objects": lambda n: "0 obj " * (n // 6),
    "obj_only": lambda n: "obj" * (n // 3),
    "white_space": lambda n: " \t\r\n" * (n // 4),
    "digits_tabs": lambda n: "0\t" * (n // 2) + "x",
    "punctuated_digits": lambda n: "-0" * (n // 2),
    "separators_before_digit_runs": lambda n: (" " + "7" * 4095) * (n // 4096),
}


@pytest.mark.parametrize("name", sorted(PATHOLOGICAL))
def test_object_test_is_linear_on_pathological_input(name):
    """Four megabytes built to make a backtracking matcher work hard must be
    answered in well under a second, as text and as bytes, and four times the
    input must not cost anything like sixteen times the time."""
    import time

    def _timed(size):
        body = PATHOLOGICAL[name](size)
        # Marker, keyword and trailer are all present, so the object test
        # itself has to go over the input; the keyword sits after the runs.
        text = "%PDF- " + body + " x obj %%EOF"
        data = text.encode("ascii")
        best = None
        for _ in range(3):
            started = time.perf_counter()
            a = pdf_text.looks_like_pdf_source(text)
            b = pdf_text._bytes_contain_pdf(data)
            elapsed = time.perf_counter() - started
            best = elapsed if best is None else min(best, elapsed)
        assert a is False and b is False
        return best

    small = _timed(1_000_000)
    large = _timed(4_000_000)
    assert large < 1.0, (name, large)
    assert large < max(small, 0.005) * 10, (name, small, large)     # linear would be about 4x


def test_whole_text_reader_is_fast_on_pathological_digit_and_space_runs(tmp_path):
    import time

    f = tmp_path / "runs.txt"
    f.write_bytes(b"notes on %PDF- " + b"0 " * 1_500_000 + b"0" * 1_000_000 + b" " * 1_000_000 + b"x obj %%EOF")
    started = time.perf_counter()
    text = _run(document_extractor.extract_text(str(f), "txt"))
    assert time.perf_counter() - started < 1.0
    assert text.startswith("notes on %PDF- 0 0 ")                  # odd, but text: read, not refused
    # The same runs ending in a real object definition are PDF syntax, and are refused as quickly.
    f.write_bytes(b"notes on %PDF- " + b"0 " * 1_500_000 + b"0" * 1_000_000 + b" " * 1_000_000 + b"obj %%EOF")
    started = time.perf_counter()
    assert _refused(f, "txt").status is PdfStatus.UNSUPPORTED_CONTENT
    assert time.perf_counter() - started < 1.0


@pytest.mark.parametrize("build", [
    lambda n: "1 " + " " * n + "obj",                              # one number, then a huge white-space run
    lambda n: "7" * n + " 0 obj",                                  # a huge number: a real match, found at once
    lambda n: "1 " + "9" * n + "  obj",
    lambda n: "a" + "5" * n + " 0 obj",                            # huge number glued to a letter: no match
    lambda n: ("a1 0 obj " * (n // 9)),                            # many near-misses
    lambda n: ("1 0 object " * (n // 11)),
])
def test_object_test_handles_long_runs_next_to_the_keyword_quickly(build):
    import time

    text = "%PDF- " + build(3_000_000) + " %%EOF"
    started = time.perf_counter()
    as_text = pdf_text.looks_like_pdf_source(text)
    as_bytes = pdf_text._bytes_contain_pdf(text.encode("ascii"))
    assert time.perf_counter() - started < 2.0
    assert as_text is as_bytes is bool(_PREVIOUS_OBJECT.search(text[:200] + text[-200:]) or
                                       _PREVIOUS_OBJECT.search(text))


def test_object_pattern_is_not_run_without_the_keyword(monkeypatch):
    class _Never:
        def search(self, value):
            raise AssertionError("pattern run on content that cannot contain an object definition")

    monkeypatch.setattr(pdf_text, "_PDF_OBJECT_REVERSED", _Never())
    monkeypatch.setattr(pdf_text, "_PDF_OBJECT_REVERSED_BYTES", _Never())
    assert pdf_text.looks_like_pdf_source("%PDF- " + "0 " * 1000 + "%%EOF") is False
    assert pdf_text._bytes_contain_pdf(b"%PDF- " + b"0 " * 1000 + b"%%EOF") is False


def test_every_pattern_in_the_reader_is_reviewed_and_pinned():
    """Every compiled pattern in pdf_text, pinned so that adding or changing
    one is a deliberate act. The only patterns with open-ended repeats are
    the reversed object pattern (keyword-anchored, see its comment) and one
    run of a single class with nothing after it."""
    src = (ROOT / "app" / "services" / "pdf_text.py").read_text(encoding="utf-8")
    patterns = sorted(re.findall(r're\.compile\(rb?"((?:[^"\\]|\\.)*)"\)', src))
    assert len(patterns) == src.count("re.compile(")
    assert patterns == sorted([
        r"[\x00-\x08\x0e-\x1f\x7f]", r"[\x00-\x08\x0e-\x1f\x7f]",
        r"[\x81\x8d\x8f\x90\x9d]",
        r"[\x80-\xff]{5,}",
        r"[\xc2-\xdf][\x80-\xbf]|[\xe0-\xef][\x80-\xbf]{2}|[\xf0-\xf4][\x80-\xbf]{3}",
        r"^[a-z0-9_]{1,64}$",
        r"\xc2[\xa0-\xbf]|\xc3[\x80-\xbf]|\xe2[\x80-\x8b][\x80-\xbf]|\xef\xbb\xbf",   # fixed-length alternatives
        r"(?<![A-Za-z])jbo\s+[0-9]+\s+[0-9]+(?![0-9A-Za-z])",
        r"(?<![A-Za-z])jbo\s+[0-9]+\s+[0-9]+(?![0-9A-Za-z])",
    ])
    open_ended = [p for p in patterns if re.search(r"(?<!\\)[+*]", p)]
    assert all(p.startswith("(?<![A-Za-z])jbo") for p in open_ended) and len(open_ended) == 2
    assert "_PDF_OBJECT = " not in src and "_PDF_OBJECT_BYTES" not in src


# ── mixed or damaged UTF-8 is not Windows-1252 ──────────────────────────────

_ASCII_BODY = ("plain ascii words here " * 40).encode("ascii")
_FR = "résumé département été reçu à Noël "

MIXED_OR_DAMAGED_UTF8 = {
    "lone_lead_byte_after_a_lower_case_letter": _ASCII_BODY + b"caf\xc3 " + _ASCII_BODY,
    "lone_lead_byte_then_punctuation": _ASCII_BODY + b"caf\xc3( " + _ASCII_BODY,
    "half_utf8_half_cp1252": _FR.encode("utf-8") * 20 + _FR.encode("cp1252") * 20,
    "quarter_utf8": _FR.encode("utf-8") * 10 + _FR.encode("cp1252") * 30,
    "tenth_utf8": _FR.encode("utf-8") * 4 + _FR.encode("cp1252") * 36,
    "one_utf8_character_in_cp1252_text": _FR.encode("cp1252") * 30 + "café".encode("utf-8") + b" " + _FR.encode("cp1252") * 30,
    "utf8_curly_quote_in_cp1252_text": _FR.encode("cp1252") * 30 + "it’s".encode("utf-8") + b" " + _FR.encode("cp1252") * 30,
    "utf8_euro_in_cp1252_text": _FR.encode("cp1252") * 30 + "12 €".encode("utf-8") + b" " + _FR.encode("cp1252") * 30,
    "utf8_with_one_byte_cut_out": (_FR * 30).encode("utf-8").replace(b"\xc3\xa9", b"\xc3", 1),
    "utf8_cut_off_mid_character_then_more_text": (_FR * 5).encode("utf-8")[:2] + b" " + _ASCII_BODY,
}

GENUINE_CP1252_EDGE_CASES = {
    # shapes that look most like UTF-8 and are nevertheless genuine Windows-1252
    "accent_then_ascii": "café au lait, déjà vu, naïve, façade. " * 10,
    "french_quotes_with_no_break_space": "Il a dit « c’est cité » puis « ARRÊTÉ ». " * 10,
    "german_quotes_after_sharp_s": "Sie sagte: “Viel Spaß” und Übung macht den Meister. Größe.\n" * 10,
    "portuguese_capitals": "Banco de SÃO PAULO, CÂMARA municipal, Ângulo e Água. " * 10,
    "all_capitals": "RÉSUMÉ DU DÉPARTEMENT – À NOËL, FAÇADE, ÜBER STRASSE.\n" * 10,
}


@pytest.mark.usefixtures("cp1252_on")
@pytest.mark.parametrize("name", sorted(MIXED_OR_DAMAGED_UTF8))
@pytest.mark.parametrize("declared", ["txt", "csv"])
def test_mixed_or_damaged_utf8_is_not_read_as_windows_1252(tmp_path, name, declared):
    data = MIXED_OR_DAMAGED_UTF8[name]
    with pytest.raises(UnicodeDecodeError):
        data.decode("utf-8")
    f = tmp_path / f"mixed.{declared}"
    f.write_bytes(data)
    assert _refused(f, declared).status is PdfStatus.UNSUPPORTED_CONTENT
    with pytest.raises(DocumentExtractionError):
        doc_extract.extract_text(data, f"mixed.{declared}")


@pytest.mark.usefixtures("cp1252_on")
@pytest.mark.parametrize("name", sorted(GENUINE_CP1252_EDGE_CASES))
def test_genuine_windows_1252_that_resembles_utf8_is_still_read(name):
    text = GENUINE_CP1252_EDGE_CASES[name]
    assert pdf_text.decode_text_detailed(text.encode("cp1252")) == (text, "cp1252")


@pytest.mark.usefixtures("cp1252_on")
def test_the_six_accepted_samples_are_still_accepted_and_why_a_lone_lead_byte_is_not_the_rule():
    """Every accented Windows-1252 letter from 0xC2 to 0xF4 is also a UTF-8
    lead byte, and in real text it is followed by ASCII. "A lead byte followed
    by a non-continuation byte" therefore describes genuine text, and as a
    rule it would refuse every sample here; the count is asserted so the
    trade-off stays visible."""
    lead_then_other = re.compile(rb"[\xc2-\xf4](?![\x80-\xbf])")
    refused_by_literal_rule = 0
    for name, text in CP1252_SAMPLES.items():
        data = text.encode("cp1252")
        assert pdf_text.decode_text_detailed(data) == (text, "cp1252"), name
        refused_by_literal_rule += bool(lead_then_other.search(data))
    assert refused_by_literal_rule == len(CP1252_SAMPLES) == 6


@pytest.mark.usefixtures("cp1252_on")
def test_known_limit_a_cut_off_character_at_the_start_of_a_word_cannot_be_told_from_real_text():
    """0xC3 followed by ASCII at the start of a word is, byte for byte, the
    Portuguese capital A-tilde. It is read; this test records that on purpose."""
    genuine = "Ângulo reto em SÃO PAULO. ".encode("cp1252") * 5
    cut_off = _ASCII_BODY + b" \xc3gua fresca " + _ASCII_BODY      # "Agua" with A-acute, second byte lost
    assert pdf_text.decode_text_detailed(genuine)[1] == "cp1252"
    assert pdf_text.decode_text_detailed(cut_off)[1] == "cp1252"


# ── Word and Excel files: off the loop, and bounded when expanded ───────────

def _zip_with(path, entries, compress=True):
    import zipfile

    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED if compress else zipfile.ZIP_STORED) as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return path


@pytest.mark.parametrize("declared", ["docx", "xlsx"])
def test_office_archive_that_expands_past_the_limit_is_refused_before_reading(tmp_path, monkeypatch, declared):
    monkeypatch.setattr(settings, "DOCUMENT_MAX_UPLOAD_BYTES", 1_000_000, raising=False)
    assert pdf_text.office_max_expanded_bytes() == 4_000_000
    # A few kilobytes on disk, five megabytes when expanded, spread over entries.
    bomb = _zip_with(tmp_path / f"big.{declared}", [(f"word/part{i}.xml", b"\0" * 1_000_000) for i in range(5)])
    assert bomb.stat().st_size < 50_000

    def _reader(path):
        raise AssertionError("the reader must not open an archive that is over the limit")

    monkeypatch.setattr(document_extractor, "_read_docx", _reader)
    monkeypatch.setattr(document_extractor, "_read_xlsx", _reader)
    error = _refused(bomb, declared)
    assert (error.status, error.limit, error.http_status, error.code) == (
        PdfStatus.LIMIT_EXCEEDED, "expanded_size", 413, "DOCUMENT_LIMIT_EXCEEDED")
    assert error.details() == {"limit": "expanded_size", "limit_value": 4_000_000, "limit_unit": "bytes",
                               "file_type_group": "office"}


def test_office_archive_within_the_limit_is_read(tmp_path):
    docx = pytest.importorskip("docx")

    document = docx.Document()
    document.add_paragraph("A synthetic paragraph for the reader, long enough to count as text.")
    path = tmp_path / "ok.docx"
    document.save(str(path))
    pdf_text.check_office_archive(path)                            # no error
    assert "synthetic paragraph" in _run(document_extractor.extract_text(str(path), "docx"))


def test_office_check_limit_is_the_upload_setting_times_a_named_factor(tmp_path, monkeypatch):
    assert pdf_text.OFFICE_MAX_EXPANSION_FACTOR == 4
    assert pdf_text.office_max_expanded_bytes() == 4 * pdf_text.max_bytes_for("office")
    archive = _zip_with(tmp_path / "a.docx", [("a.xml", b"x" * 3000)])
    monkeypatch.setattr(settings, "DOCUMENT_MAX_UPLOAD_BYTES", 1000, raising=False)
    pdf_text.check_office_archive(archive)                         # 3000 <= 4000
    archive = _zip_with(tmp_path / "b.docx", [("a.xml", b"x" * 2500), ("b.xml", b"x" * 2500)])
    with pytest.raises(DocumentExtractionError) as exc:
        pdf_text.check_office_archive(archive)
    assert exc.value.limit == "expanded_size"
    not_a_zip = tmp_path / "legacy.doc"
    not_a_zip.write_bytes(b"\xd0\xcf\x11\xe0 legacy")
    pdf_text.check_office_archive(not_a_zip)                       # left to the reader, as before


@pytest.mark.parametrize("declared, reader", [("docx", "_read_docx"), ("xlsx", "_read_xlsx")])
def test_word_and_excel_reads_do_not_block_the_event_loop(tmp_path, monkeypatch, declared, reader):
    import threading
    import time

    f = _zip_with(tmp_path / f"a.{declared}", [("content.xml", b"<x/>")])
    where = {}

    def _slow(path):
        where["thread"] = threading.get_ident()
        time.sleep(0.6)
        return "text from the stand-in reader, long enough to be returned"

    monkeypatch.setattr(document_extractor, reader, _slow)

    async def _main():
        where["loop"] = threading.get_ident()
        return await _ticks_while(lambda: document_extractor.extract_text(str(f), declared))

    text, ticks = _run(_main())
    assert text.startswith("text from the stand-in reader")
    assert where["thread"] != where["loop"] and ticks >= 10


def test_http_expanded_size_refusal_carries_the_limit(http2, tmp_path, monkeypatch):
    data = _zip_with(tmp_path / "big.docx", [(f"word/p{i}.xml", b"\0" * 300_000) for i in range(5)]).read_bytes()
    monkeypatch.setattr(settings, "DOCUMENT_MAX_UPLOAD_BYTES", 200_000, raising=False)
    assert len(data) < 200_000
    response = _post(http2, "big.docx", data)
    body = response.json()
    assert response.status_code == 413, response.text
    assert (body["code"], body["limit"], body["limit_value"], body["limit_unit"], body["file_type_group"]) == (
        "DOCUMENT_LIMIT_EXCEEDED", "expanded_size", 800_000, "bytes", "office")
    assert http2.model_calls == []


# ── a busy reader is never passed off silently as "no text" ─────────────────

@pytest.mark.parametrize("status", ["user_busy", "reader_busy", "service_unavailable"])
def test_callers_that_return_empty_text_say_so_when_the_reader_was_not_available(tmp_path, monkeypatch, caplog, status):
    pdf = _text_pdf(tmp_path / "t.pdf", [WORDS])
    monkeypatch.setattr(document_processor, "extract_pdf_text",
                        lambda path, limits=None, *, user_key=None: pdf_text.PdfResult(PdfStatus(status)))
    with caplog.at_level("WARNING"):
        assert ai_engine._try_extract_text(str(pdf), "user-1") == ""
        document = types.SimpleNamespace(id="d", user_id="user-1", file_path=str(pdf), content="")
        assert _run(document_processor.ensure_document_text(document)) == ""
    warnings = [r.getMessage() for r in caplog.records if "NOT ATTEMPTED" in r.getMessage()]
    assert len(warnings) == 2 and all(status in message for message in warnings)
    # The processor's own result is not silent: it carries the status and the fixed sentence.
    result = document_processor.extract_text(str(pdf), "user-1")
    assert result["status"] == status and result["text"] == "" and result["error"] == pdf_text.USER_MESSAGES[PdfStatus(status)]


def test_routes_answer_user_busy_as_a_typed_error_not_as_empty_text():
    for relative in ("app/api/routes.py", "app/api/wow_routes.py", "app/api/healthcare_claims_routes.py"):
        src = (ROOT / relative).read_text(encoding="utf-8")
        for block in re.findall(r"await extract_text\(.*?except Exception as e:", src, flags=re.S):
            assert "except DocumentExtractionError as e:" in block
            assert "return extraction_error_response(e, document_id=doc.id)" in block


# ── more UTF-8 shapes that refuse the Windows-1252 reading ──────────────────

_MORE_UTF8_SHAPES = {
    "byte_order_mark_mid_file": b"\xef\xbb\xbf",
    "right_arrow": "\u2192".encode("utf-8"),
    "thin_space": "\u2009".encode("utf-8"),
    "not_equal": "\u2260".encode("utf-8"),
    "left_arrow": "\u2190".encode("utf-8"),
    "bullet": "\u2022".encode("utf-8"),
    "euro": "\u20ac".encode("utf-8"),
    "trade_mark": "\u2122".encode("utf-8"),
}


@pytest.mark.usefixtures("cp1252_on")
@pytest.mark.parametrize("name", sorted(_MORE_UTF8_SHAPES))
@pytest.mark.parametrize("declared", ["txt", "csv"])
def test_utf8_marks_and_symbols_inside_legacy_text_refuse_the_windows_1252_reading(tmp_path, name, declared):
    legacy = CP1252_SAMPLES["french"].encode("cp1252")
    shape = _MORE_UTF8_SHAPES[name]
    assert shape[0] in (0xE2, 0xEF) and len(shape) == 3
    data = legacy * 20 + b" word " + shape + b" word " + legacy * 20
    with pytest.raises(UnicodeDecodeError):
        data.decode("utf-8")
    assert pdf_text._cp1252_text(data, declared == "csv") is None
    f = tmp_path / f"mixed.{declared}"
    f.write_bytes(data)
    assert _refused(f, declared).status is PdfStatus.UNSUPPORTED_CONTENT
    # The legacy text alone is still read with the setting on.
    assert pdf_text._cp1252_text(legacy * 40, False) is not None


# ── the bytes helper used by the resume / proposal routers ──────────────────

def test_docx_bytes_helper_refuses_an_archive_that_expands_past_the_limit(tmp_path, monkeypatch):
    docx = pytest.importorskip("docx")

    monkeypatch.setattr(settings, "DOCUMENT_MAX_UPLOAD_BYTES", 1_000_000, raising=False)
    bomb = _zip_with(tmp_path / "big.docx", [(f"word/part{i}.xml", b"\0" * 1_000_000) for i in range(5)]).read_bytes()
    assert len(bomb) < 50_000

    def _reader(*args, **kwargs):
        raise AssertionError("the reader must not open an archive that is over the limit")

    monkeypatch.setattr(docx, "Document", _reader)
    for call in (lambda: doc_extract.extract_text_from_docx(bomb), lambda: doc_extract.extract_text(bomb, "CV.docx")):
        with pytest.raises(DocumentExtractionError) as exc:
            call()
        assert (exc.value.status, exc.value.limit, exc.value.http_status, exc.value.group) == (
            PdfStatus.LIMIT_EXCEEDED, "expanded_size", 413, "office")
    # Over the upload size itself.
    monkeypatch.setattr(settings, "DOCUMENT_MAX_UPLOAD_BYTES", 1000, raising=False)
    with pytest.raises(DocumentExtractionError) as exc:
        doc_extract.extract_text_from_docx(bomb)
    assert exc.value.limit == "file_size"


def test_docx_bytes_helper_still_reads_an_ordinary_document():
    docx = pytest.importorskip("docx")

    document = docx.Document()
    document.add_paragraph("A synthetic paragraph for the bytes helper.")
    buffer = io.BytesIO()
    document.save(buffer)
    pdf_text.check_office_archive_bytes(buffer.getvalue())         # no error
    pdf_text.check_office_archive_bytes(b"\xd0\xcf\x11\xe0 not a zip")  # left to the reader
    assert "synthetic paragraph" in doc_extract.extract_text_from_docx(buffer.getvalue())


def test_doc_extract_docx_callers_are_synchronous_so_the_check_is_in_the_helper():
    """The routers that use this helper call it directly from their handlers
    and are not mounted in app.main; the bound is applied inside the helper."""
    main_src = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    src = (ROOT / "app" / "services" / "doc_extract.py").read_text(encoding="utf-8")
    body = src.split("def extract_text_from_docx", 1)[1].split("\ndef ", 1)[0]
    assert body.index("check_office_archive_bytes(file_bytes)") < body.index("Document(io.BytesIO(file_bytes))")
    for router in ("ai_analysis", "ats", "ats_agent", "proposal_library", "staffing"):
        assert f"routers.{router}" not in main_src and f"routers import {router}" not in main_src


# ── a size refusal names the right kind of file ─────────────────────────────

@pytest.mark.parametrize("limit, group, says_pdf", [
    ("expanded_size", "office", False), ("file_size", "office", False), ("file_size", "text", False),
    ("file_size", "image", False), ("file_size", "other", False), ("file_size", None, False),
    ("file_size", "pdf", True), ("pages", "pdf", True), ("pages", None, True), ("time", None, True),
    ("memory", None, True), ("parser", None, True), (None, None, True),
])
def test_limit_message_says_pdf_only_for_a_pdf(limit, group, says_pdf):
    error = DocumentExtractionError(PdfStatus.LIMIT_EXCEEDED, limit, group=group)
    assert error.user_message and error.http_status == 413
    assert ("PDF" in error.user_message) is says_pdf
    assert (error.user_message == pdf_text.FILE_LIMIT_MESSAGE) is (not says_pdf)
    assert error.user_message == pdf_text.user_message(PdfStatus.LIMIT_EXCEEDED, limit, group)


def test_other_messages_do_not_depend_on_the_group():
    for status in PdfStatus:
        if status in (PdfStatus.LIMIT_EXCEEDED, PdfStatus.TEXT_EXTRACTED):
            continue
        assert pdf_text.user_message(status, None, "office") == pdf_text.user_message(status) != ""


def test_http_office_size_refusal_does_not_call_the_file_a_pdf(http2, tmp_path, monkeypatch):
    data = _zip_with(tmp_path / "big.docx", [(f"word/p{i}.xml", b"\0" * 300_000) for i in range(5)]).read_bytes()
    monkeypatch.setattr(settings, "DOCUMENT_MAX_UPLOAD_BYTES", 200_000, raising=False)
    response = _post(http2, "big.docx", data)
    assert response.status_code == 413, response.text
    assert "PDF" not in response.json()["error"] and response.json()["error"] == pdf_text.FILE_LIMIT_MESSAGE

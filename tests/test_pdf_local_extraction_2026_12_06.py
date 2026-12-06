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
    assert roots <= {"json", "sys", "time", "resource", "pypdf"}


@pytest.mark.parametrize("stdout", [
    b"", b"not json", b'{"status": "ocr_disabled", "text": "x"}', b'{"status": "bogus"}',
    b'{"status": "text_extracted", "text": 5}', b'{"status": "malformed", "text": "%PDF-1.4 raw", "reason": "C:/secret/path"}',
])
def test_untrusted_worker_output_never_becomes_text(tmp_path, monkeypatch, stdout):
    fake = tmp_path / "fake.py"
    fake.write_text(f"import sys\nsys.stdout.buffer.write({stdout!r})\n", encoding="utf-8")
    monkeypatch.setattr(pdf_text, "_WORKER", fake)
    result = extract_pdf_text(_text_pdf(tmp_path / "t.pdf", [WORDS]))
    assert result.status in (PdfStatus.MALFORMED, PdfStatus.NO_EXTRACTABLE_TEXT)
    assert result.text == ""
    assert result.reason in (None, "parse_error", "worker_failed", "worker_output_rejected", "no_text_layer")


def test_oversized_worker_output_is_rejected(tmp_path, monkeypatch):
    fake = tmp_path / "big.py"
    fake.write_text("import sys\nsys.stdout.buffer.write(b'x' * 5_000_000)\n", encoding="utf-8")
    monkeypatch.setattr(pdf_text, "_WORKER", fake)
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
    assert (result.status, result.limit) == (PdfStatus.LIMIT_EXCEEDED, "busy")
    assert DocumentExtractionError(result.status, result.limit).http_status == 503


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
    assert src.count("_read_txt(path)") == 1            # only the txt branch
    assert "latin-1" in src and "PyPDF2" not in src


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

@pytest.mark.parametrize("status, limit, http, code", [
    (PdfStatus.NO_EXTRACTABLE_TEXT, None, 400, "DOCUMENT_NO_EXTRACTABLE_TEXT"),
    (PdfStatus.ENCRYPTED, None, 422, "DOCUMENT_ENCRYPTED"),
    (PdfStatus.MALFORMED, None, 422, "DOCUMENT_MALFORMED"),
    (PdfStatus.OCR_DISABLED, None, 422, "DOCUMENT_OCR_DISABLED"),
    (PdfStatus.UNSUPPORTED_CONTENT, None, 422, "DOCUMENT_UNSUPPORTED_CONTENT"),
    (PdfStatus.LIMIT_EXCEEDED, "pages", 413, "DOCUMENT_LIMIT_EXCEEDED"),
    (PdfStatus.LIMIT_EXCEEDED, "busy", 503, "DOCUMENT_LIMIT_EXCEEDED"),
])
def test_status_maps_to_a_controlled_http_answer(status, limit, http, code):
    exc = document_extractor.extraction_http_exception(DocumentExtractionError(status, limit))
    assert exc.status_code == http
    assert exc.detail["code"] == code and len(exc.detail["error"]) > 30
    assert not re.search(r"[A-Za-z]:\\|/tmp|\.pdf\b|Traceback|pypdf", exc.detail["error"])


def test_error_handler_renders_message_and_code():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.main import app as real_app

    probe = FastAPI()
    for exc_class, handler in real_app.exception_handlers.items():
        probe.add_exception_handler(exc_class, handler)

    @probe.get("/probe")
    async def _probe():
        raise document_extractor.extraction_http_exception(DocumentExtractionError(PdfStatus.ENCRYPTED))

    response = TestClient(probe).get("/probe")
    body = response.json()
    assert response.status_code == 422
    assert body["code"] == "DOCUMENT_ENCRYPTED" and "password-protected" in body["error"]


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


def test_looks_like_pdf_source():
    assert pdf_text.looks_like_pdf_source("%PDF-1.4\n1 0 obj")
    assert not pdf_text.looks_like_pdf_source("A report about the PDF format and its history. " * 20)
    assert not pdf_text.looks_like_pdf_source(None)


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

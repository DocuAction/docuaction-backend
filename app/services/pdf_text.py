"""Local text extraction for uploaded PDFs, with limits and typed outcomes.

This is the only place the document services read an uploaded PDF. It never
sends the file anywhere, never returns file bytes as text, and never raises:
every outcome is a `PdfResult` with a `PdfStatus`.

The parse itself runs in a short-lived child process (`pdf_text_worker.py`):

* the wall-clock limit is real - the child is killed when it expires, which a
  thread cannot be;
* pypdf's resource limits are lowered for untrusted input in that process
  only, so the report engine (which reads PDFs this application rendered
  itself) keeps pypdf's defaults;
* a parser crash or memory blow-up ends the child, not the API worker.

Limits come from `app.core.config.settings` (PDF_MAX_*). Whether a document
may be sent to an external OCR / AI provider is a separate switch,
DOCUMENT_EXTERNAL_OCR_ENABLED, which is off unless an operator turns it on;
`external_ocr_enabled()` is the single place that reads it.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess  # nosec B404 - fixed argv, no shell; see _run_worker
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Optional, Union

logger = logging.getLogger("docuaction.pdf_text")

_WORKER = Path(__file__).with_name("pdf_text_worker.py")
_CHILD_ENV = ("SYSTEMROOT", "PATH", "LANG", "LC_ALL", "TEMP", "TMP")
_PDF_MAGIC = b"%PDF-"
_MAGIC_WINDOW = 1024


class PdfStatus(str, Enum):
    TEXT_EXTRACTED = "text_extracted"
    NO_EXTRACTABLE_TEXT = "no_extractable_text"
    ENCRYPTED = "encrypted"
    MALFORMED = "malformed"
    LIMIT_EXCEEDED = "limit_exceeded"
    OCR_DISABLED = "ocr_disabled"
    UNSUPPORTED_CONTENT = "unsupported_content"
    # Not about the document: the reader has no free slot right now, or the
    # reader itself is not working. Both are retryable and never mark a
    # document as failed.
    READER_BUSY = "reader_busy"
    SERVICE_UNAVAILABLE = "service_unavailable"


@dataclass(frozen=True)
class PdfLimits:
    max_file_bytes: int
    max_pages: int
    max_chars: int
    max_seconds: float
    max_memory_mb: int
    max_stream_bytes: int
    min_text_chars: int


@dataclass(frozen=True)
class PdfResult:
    status: PdfStatus
    text: str = ""
    pages: int = 0
    pages_read: int = 0
    truncated: bool = False
    limit: Optional[str] = None     # file_size | pages | chars | time | memory | parser
    reason: Optional[str] = None    # short machine reason; never a path, never file content

    @property
    def ok(self) -> bool:
        return self.status is PdfStatus.TEXT_EXTRACTED

    @property
    def chars(self) -> int:
        return len(self.text)


# What a person is told. No file names, paths or parser messages.
USER_MESSAGES = {
    PdfStatus.NO_EXTRACTABLE_TEXT: (
        "This PDF has no readable text layer (it may be a scan or contain only images), "
        "so its text could not be extracted. Upload a text-based PDF or a DOCX file."
    ),
    PdfStatus.ENCRYPTED: (
        "This PDF is password-protected and cannot be read. Remove the password and upload it again."
    ),
    PdfStatus.MALFORMED: (
        "This file could not be read as a PDF. It may be damaged or incomplete. "
        "Re-export the document and upload it again."
    ),
    PdfStatus.LIMIT_EXCEEDED: (
        "This PDF is larger or more complex than this service accepts, so it was not processed. "
        "Split the document and upload the parts separately."
    ),
    PdfStatus.OCR_DISABLED: (
        "Reading text from images or scanned documents is not enabled on this system, "
        "so this file was not processed. Upload a text-based PDF or a DOCX file."
    ),
    PdfStatus.UNSUPPORTED_CONTENT: (
        "This file's content does not match a readable document of its type, so it was not processed. "
        "Upload a text-based PDF, a DOCX file or a plain-text file. Text and CSV files must be saved as UTF-8."
    ),
    PdfStatus.READER_BUSY: "The document reader is busy with other files. Try again in a moment.",
    PdfStatus.SERVICE_UNAVAILABLE: (
        "The document reader is temporarily unavailable. Your file was not processed; try again later."
    ),
}

# HTTP status a route answers with. no_extractable_text keeps the 400 these
# routes already returned for "could not extract readable text".
HTTP_STATUS = {
    PdfStatus.NO_EXTRACTABLE_TEXT: 400,
    PdfStatus.ENCRYPTED: 422,
    PdfStatus.MALFORMED: 422,
    PdfStatus.OCR_DISABLED: 422,
    PdfStatus.UNSUPPORTED_CONTENT: 422,
    PdfStatus.LIMIT_EXCEEDED: 413,
    PdfStatus.READER_BUSY: 503,
    PdfStatus.SERVICE_UNAVAILABLE: 503,
}
# Seconds a client is told to wait before retrying a transient outcome.
RETRY_AFTER = {PdfStatus.READER_BUSY: 5, PdfStatus.SERVICE_UNAVAILABLE: 60}


def user_message(status: PdfStatus, limit: Optional[str] = None) -> str:
    return USER_MESSAGES.get(status, "")


class DocumentExtractionError(Exception):
    """A document could not be turned into text, for a known, reportable reason.

    Carries the status, the fixed message to show the user (no path, no file
    name, no parser text), a machine code and the HTTP status a route should
    answer with. Routes catch this before their generic handler, so these
    outcomes are never a 500.
    """

    def __init__(self, status: PdfStatus, limit: Optional[str] = None):
        self.status = status
        self.limit = limit
        self.user_message = user_message(status, limit)
        self.code = "DOCUMENT_" + status.value.upper()
        self.http_status = HTTP_STATUS.get(status, 422)
        # Transient: says nothing about the document, so the caller must not
        # record the document as failed.
        self.transient = status in RETRY_AFTER
        self.retry_after = RETRY_AFTER.get(status)
        super().__init__(f"document extraction: {status.value}")


def external_ocr_enabled() -> bool:
    """True only when an operator has explicitly enabled external OCR.

    Any failure to read the setting counts as disabled.
    """
    try:
        from app.core.config import settings
        return getattr(settings, "DOCUMENT_EXTERNAL_OCR_ENABLED", False) is True
    except Exception:  # noqa: BLE001 - fail closed
        return False


def current_limits() -> PdfLimits:
    from app.core.config import settings

    def _positive(name: str, default):
        try:
            value = type(default)(getattr(settings, name, default))
        except (TypeError, ValueError):
            return default
        return value if value > 0 else default

    return PdfLimits(
        max_file_bytes=_positive("PDF_MAX_FILE_BYTES", 25 * 1024 * 1024),
        max_pages=_positive("PDF_MAX_PAGES", 500),
        max_chars=_positive("PDF_MAX_EXTRACTED_CHARS", 1_000_000),
        max_seconds=_positive("PDF_MAX_SECONDS", 20.0),
        max_memory_mb=_positive("PDF_MAX_MEMORY_MB", 1024),
        max_stream_bytes=_positive("PDF_MAX_STREAM_BYTES", 25 * 1024 * 1024),
        min_text_chars=_positive("PDF_MIN_TEXT_CHARS", 20),
    )


def is_pdf_file(path: Union[str, os.PathLike]) -> bool:
    """True when the file BEGINS as a PDF (after an optional byte-order mark
    and white space), whatever it is named. Such a file is parsed as a PDF.

    A file that merely contains the marker further in is not "a PDF" here:
    it is either text that mentions the format, which the text readers accept,
    or a PDF behind a text preamble, which they refuse (decode_text_strict).
    """
    try:
        with open(path, "rb") as handle:
            head = handle.read(_MAGIC_WINDOW)
    except OSError:
        return False
    for bom in (b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff"):
        if head.startswith(bom):
            head = head[len(bom):]
            break
    return head.lstrip(b" \t\r\n\x0c\x00").startswith(_PDF_MAGIC)


def _has_pdf_header(path: Union[str, os.PathLike]) -> bool:
    """A file declared as a PDF is handed to the parser when the marker is in
    its first bytes (parsers tolerate a little leading junk)."""
    try:
        with open(path, "rb") as handle:
            return _PDF_MAGIC in handle.read(_MAGIC_WINDOW)
    except OSError:
        return False


_PDF_STRUCTURE = ("endobj", "startxref", "%%EOF")
_PDF_OBJECT = re.compile(r"(?<![0-9A-Za-z])[0-9]+\s+[0-9]+\s+obj(?![A-Za-z])")
# C0 controls other than tab, LF, VT, FF, CR, plus DEL. Text files do not
# contain them; compressed or binary data almost always does.
_BINARY_BYTES = re.compile(rb"[\x00-\x08\x0e-\x1f\x7f]")
_BINARY_CHARS = re.compile("[\x00-\x08\x0e-\x1f\x7f]")
_PDF_OBJECT_BYTES = re.compile(rb"(?<![0-9A-Za-z])[0-9]+\s+[0-9]+\s+obj(?![A-Za-z])")


def _bytes_contain_pdf(data: bytes) -> bool:
    """The same test as looks_like_pdf_source, on the raw bytes, so that no
    choice of text encoding can hide file syntax from it."""
    if _PDF_MAGIC not in data or not _PDF_OBJECT_BYTES.search(data):
        return False
    return any(token.encode("ascii") in data for token in _PDF_STRUCTURE)


def looks_like_pdf_source(text: object) -> bool:
    """True when a string contains PDF file syntax rather than document text.

    The whole string is examined. The header marker on its own is not enough
    (ordinary text may mention it); an object definition and a structural
    keyword must be present too.
    """
    if not isinstance(text, str) or "%PDF-" not in text:
        return False
    if not _PDF_OBJECT.search(text):
        return False
    return any(token in text for token in _PDF_STRUCTURE)


def decode_text_strict(data: bytes) -> str:
    """Decode the bytes of a text upload, or raise DocumentExtractionError.

    The WHOLE content is checked, not a prefix. Accepted: UTF-8 (with or
    without BOM) and UTF-16 with a BOM, containing no binary control
    characters and no embedded PDF. Legacy single-byte text (cp1252) is
    accepted only when TEXT_LEGACY_CP1252_ENABLED is on, under the same
    checks. There is no decode that cannot fail: content that is not text is
    refused as `unsupported_content`, never returned.
    """
    refuse = DocumentExtractionError(PdfStatus.UNSUPPORTED_CONTENT)
    if _bytes_contain_pdf(data):
        raise refuse
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        try:
            text = data.decode("utf-16")
        except UnicodeError:
            raise refuse
        if _BINARY_CHARS.search(text):
            raise refuse
    else:
        if _BINARY_BYTES.search(data):
            raise refuse
        try:
            text = data.decode("utf-8-sig")
        except UnicodeError:
            if not _legacy_text_enabled():
                raise refuse
            try:
                text = data.decode("cp1252")
            except UnicodeError:
                raise refuse
    if looks_like_pdf_source(text):
        raise refuse
    return text


def read_text_strict(path: Union[str, os.PathLike]) -> str:
    """Read a text upload from disk through decode_text_strict, size-bounded."""
    cap = _text_max_bytes()
    try:
        if os.path.getsize(path) > cap:
            raise DocumentExtractionError(PdfStatus.LIMIT_EXCEEDED, "file_size")
        chunks, total = [], 0
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > cap:
                    raise DocumentExtractionError(PdfStatus.LIMIT_EXCEEDED, "file_size")
                chunks.append(chunk)
    except OSError:
        raise DocumentExtractionError(PdfStatus.UNSUPPORTED_CONTENT)
    return decode_text_strict(b"".join(chunks))


def _legacy_text_enabled() -> bool:
    try:
        from app.core.config import settings
        return getattr(settings, "TEXT_LEGACY_CP1252_ENABLED", False) is True
    except Exception:  # noqa: BLE001
        return False


def _text_max_bytes() -> int:
    try:
        from app.core.config import settings
        value = int(getattr(settings, "TEXT_MAX_FILE_BYTES", 25 * 1024 * 1024))
    except Exception:  # noqa: BLE001
        value = 25 * 1024 * 1024
    return value if value > 0 else 25 * 1024 * 1024


_slots_lock = threading.Lock()
_slots: Optional[threading.BoundedSemaphore] = None
_slots_size = 0


def _worker_slots() -> threading.BoundedSemaphore:
    """At most PDF_MAX_CONCURRENT parser processes per API worker process."""
    global _slots, _slots_size
    try:
        from app.core.config import settings
        size = int(getattr(settings, "PDF_MAX_CONCURRENT", 2))
    except Exception:  # noqa: BLE001
        size = 2
    size = size if size > 0 else 2
    with _slots_lock:
        if _slots is None or size != _slots_size:
            _slots, _slots_size = threading.BoundedSemaphore(size), size
        return _slots


def _read_bounded(stream, cap: int, sink: list) -> None:
    try:
        sink.append(stream.read(cap + 1))
    except Exception:  # noqa: BLE001
        sink.append(b"")


def _run_worker(path: str, limits: PdfLimits) -> PdfResult:
    payload = json.dumps({
        "max_pages": limits.max_pages,
        "max_chars": limits.max_chars,
        "max_seconds": limits.max_seconds,
        "max_memory_mb": limits.max_memory_mb,
        "max_stream_bytes": limits.max_stream_bytes,
        "min_text_chars": limits.min_text_chars,
    })
    # Fixed interpreter and script, list argv, no shell. -I keeps the child
    # away from PYTHON* variables, the user site and the working directory.
    argv = [sys.executable, "-I", str(_WORKER), os.path.abspath(path), payload]
    # The child gets no application secret: only what an interpreter needs to
    # start. No API key, database URL or signing key is inherited.
    env = {k: v for k, v in os.environ.items() if k.upper() in _CHILD_ENV}
    # JSON with ensure_ascii is at most 6 bytes per character, plus the envelope.
    cap = limits.max_chars * 6 + 4096

    slots = _worker_slots()
    if not slots.acquire(timeout=limits.max_seconds):
        return PdfResult(PdfStatus.READER_BUSY)
    try:
        try:
            proc = subprocess.Popen(  # nosec B603
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env,
                cwd=tempfile.gettempdir(),
            )
        except OSError:
            logger.error("pdf text worker could not be started")
            return PdfResult(PdfStatus.SERVICE_UNAVAILABLE, reason="worker_unavailable")

        sink: list = []
        reader = threading.Thread(target=_read_bounded, args=(proc.stdout, cap, sink), daemon=True)
        reader.start()
        # The child also watches the clock between pages; the grace second
        # lets it report "time" itself before it is killed.
        reader.join(limits.max_seconds + 1.0)
        timed_out = reader.is_alive()
        if timed_out or proc.poll() is None:
            proc.kill()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        reader.join(2.0)
        try:
            proc.stdout.close()
        except Exception:  # noqa: BLE001
            pass
        if timed_out:
            return PdfResult(PdfStatus.LIMIT_EXCEEDED, limit="time")
        raw = sink[0] if sink else b""
        returncode = proc.returncode
    finally:
        slots.release()

    if len(raw) > cap:
        return PdfResult(PdfStatus.MALFORMED, reason="worker_output_rejected")
    try:
        out = json.loads(raw.decode("utf-8"))
        if out["status"] == "service_fault":
            # The child could not apply its limits: a fault of this service,
            # not of the document. Parsing was not attempted.
            logger.error("pdf text worker cannot apply parser limits: %s", _key_names(out.get("missing")))
            _mark_worker_unready("parser_limits_unavailable")
            return PdfResult(PdfStatus.SERVICE_UNAVAILABLE, reason="parser_limits_unavailable")
        status = PdfStatus(out["status"])
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        # No well-formed answer: the child died (memory or CPU limit, or a
        # crash in the parser). Either way the file is not usable.
        if returncode is not None and (returncode < 0 or returncode in (137, 139)):
            return PdfResult(PdfStatus.LIMIT_EXCEEDED, limit="memory")
        return PdfResult(PdfStatus.MALFORMED, reason="worker_failed")

    if status not in (PdfStatus.TEXT_EXTRACTED, PdfStatus.NO_EXTRACTABLE_TEXT, PdfStatus.ENCRYPTED,
                      PdfStatus.MALFORMED, PdfStatus.LIMIT_EXCEEDED):
        return PdfResult(PdfStatus.MALFORMED, reason="worker_output_rejected")
    text = out.get("text") or ""
    if status is not PdfStatus.TEXT_EXTRACTED or not isinstance(text, str):
        text = ""
    if len(text) > limits.max_chars:
        return PdfResult(PdfStatus.MALFORMED, reason="worker_output_rejected")
    if status is PdfStatus.TEXT_EXTRACTED and not text.strip():
        status = PdfStatus.NO_EXTRACTABLE_TEXT
    # Reasons and limits are tokens from a fixed vocabulary, never free text.
    limit = out.get("limit") if out.get("limit") in _LIMIT_TOKENS else None
    reason = out.get("reason") if out.get("reason") in _REASON_TOKENS else None
    if status is PdfStatus.MALFORMED:
        reason = "parse_error"

    def _count(key: str) -> int:
        value = out.get(key)
        return value if isinstance(value, int) and 0 <= value < 10_000_000 else 0

    return PdfResult(
        status=status,
        text=text,
        pages=_count("pages"),
        pages_read=_count("pages_read"),
        truncated=out.get("truncated") is True,
        limit=limit,
        reason=reason,
    )


_LIMIT_TOKENS = ("pages", "chars", "time", "memory", "parser")
_REASON_TOKENS = ("password_required", "no_pages", "no_text_layer")

# Worker self-test: worker script path -> (ok, checked_at, reason).
_ready: dict = {}
_ready_lock = threading.Lock()
_READY_RETRY_SECONDS = 60.0
_SELF_TEST_SECONDS = 30.0


def _mark_worker_unready(reason: str) -> None:
    with _ready_lock:
        previous = _ready.get(str(_WORKER))
        _ready[str(_WORKER)] = (False, time.monotonic(), reason)
    if not previous or previous[0]:
        # Once per change of state, not once per upload.
        logger.error("pdf text worker is NOT usable (%s): PDF uploads are answered "
                     "'service_unavailable' until it passes its self-test", reason)


_KEY_NAME = re.compile(r"^[a-z0-9_]{1,64}$")


def _key_names(value: object) -> str:
    """Limit-key names reported by the child, for the operator log. Only
    plain identifiers are kept, so nothing else can be written through here."""
    if not isinstance(value, list):
        return "unknown"
    names = [v for v in value[:32] if isinstance(v, str) and _KEY_NAME.match(v)]
    return ",".join(names) or "unknown"


def _worker_self_test() -> Optional[str]:
    """Run the child once without a document, under the same process limits
    a real parse gets. Returns None when it works, otherwise a short reason."""
    try:
        limits = current_limits()
        spec = json.dumps({"max_memory_mb": limits.max_memory_mb, "max_seconds": _SELF_TEST_SECONDS,
                           "max_stream_bytes": limits.max_stream_bytes, "max_pages": limits.max_pages})
    except Exception:  # noqa: BLE001
        return "settings_unavailable"
    argv = [sys.executable, "-I", str(_WORKER), "--self-test", spec]
    env = {k: v for k, v in os.environ.items() if k.upper() in _CHILD_ENV}
    try:
        done = subprocess.run(  # nosec B603
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=env, cwd=tempfile.gettempdir(), timeout=_SELF_TEST_SECONDS, check=False,
        )
    except subprocess.TimeoutExpired:
        return "self_test_timeout"
    except OSError:
        return "worker_unavailable"
    try:
        out = json.loads(done.stdout[:65536].decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return "self_test_no_answer"
    if not isinstance(out, dict):
        return "self_test_no_answer"
    if out.get("status") == "service_fault":
        logger.error("pdf text worker cannot apply parser limits: %s", _key_names(out.get("missing")))
        return "parser_limits_unavailable"
    if out.get("status") != "self_test_ok" or out.get("missing") != []:
        return "self_test_failed"
    return None


_self_test_lock = threading.Lock()


def worker_ready() -> bool:
    """True when the parser child starts, imports its parser, applies every
    limit and reads a document. Checked on first use and cached; a failure is
    re-checked after a minute. A broken child is a fault of this service and
    is reported as such, not as a damaged document."""
    key = str(_WORKER)
    with _ready_lock:
        state = _ready.get(key)
        if state and (state[0] or time.monotonic() - state[1] < _READY_RETRY_SECONDS):
            return state[0]
    # One self-test at a time; requests that arrive meanwhile wait for its
    # answer instead of each starting a child of their own.
    with _self_test_lock:
        with _ready_lock:
            state = _ready.get(key)
            if state and (state[0] or time.monotonic() - state[1] < _READY_RETRY_SECONDS):
                return state[0]
        reason = _worker_self_test()
        if reason is None:
            with _ready_lock:
                _ready[key] = (True, time.monotonic(), None)
            logger.info("pdf text worker self-test passed")
            return True
        _mark_worker_unready(reason)
        return False


def extract_pdf_text(path: Union[str, os.PathLike], limits: Optional[PdfLimits] = None) -> PdfResult:
    """Extract the text layer of a local PDF. Blocking; never raises."""
    try:
        limits = limits or current_limits()
        path = os.fspath(path)
        try:
            size = os.path.getsize(path)
        except OSError:
            return PdfResult(PdfStatus.MALFORMED, reason="unreadable")
        if size > limits.max_file_bytes:
            result = PdfResult(PdfStatus.LIMIT_EXCEEDED, limit="file_size")
        elif size == 0 or not _has_pdf_header(path):
            result = PdfResult(PdfStatus.MALFORMED, reason="not_a_pdf")
        elif not worker_ready():
            result = PdfResult(PdfStatus.SERVICE_UNAVAILABLE, reason="worker_self_test")
        else:
            result = _run_worker(path, limits)
    except Exception:  # noqa: BLE001 - contract: never raises
        logger.exception("pdf text extraction failed unexpectedly")
        result = PdfResult(PdfStatus.MALFORMED, reason="internal_error")
    # Metadata only: no file name, no path, no content.
    if result.truncated:
        logger.warning("pdf_text output truncated at the character limit (pages_read=%s of %s)",
                       result.pages_read, result.pages)
    logger.info(
        "pdf_text status=%s pages=%s pages_read=%s chars=%s truncated=%s limit=%s reason=%s",
        result.status.value, result.pages, result.pages_read, result.chars,
        result.truncated, result.limit, result.reason,
    )
    return result

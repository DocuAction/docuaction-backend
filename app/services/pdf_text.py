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
import subprocess  # nosec B404 - fixed argv, no shell; see _run_worker
import sys
import tempfile
import threading
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Optional, Union

logger = logging.getLogger("docuaction.pdf_text")

_WORKER = Path(__file__).with_name("pdf_text_worker.py")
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
    limit: Optional[str] = None     # file_size | pages | chars | time | memory | parser | busy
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
        "Upload a text-based PDF, a DOCX file or a plain-text file."
    ),
}
BUSY_MESSAGE = "The document reader is busy with other files. Try again in a moment."

# HTTP status a route answers with. no_extractable_text keeps the 400 these
# routes already returned for "could not extract readable text".
HTTP_STATUS = {
    PdfStatus.NO_EXTRACTABLE_TEXT: 400,
    PdfStatus.ENCRYPTED: 422,
    PdfStatus.MALFORMED: 422,
    PdfStatus.OCR_DISABLED: 422,
    PdfStatus.UNSUPPORTED_CONTENT: 422,
    PdfStatus.LIMIT_EXCEEDED: 413,
}


def user_message(status: PdfStatus, limit: Optional[str] = None) -> str:
    if status is PdfStatus.LIMIT_EXCEEDED and limit == "busy":
        return BUSY_MESSAGE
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
        self.http_status = 503 if limit == "busy" else HTTP_STATUS.get(status, 422)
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
    """True when the file's own bytes say it is a PDF, whatever it is named."""
    try:
        with open(path, "rb") as handle:
            return _PDF_MAGIC in handle.read(_MAGIC_WINDOW)
    except OSError:
        return False


def looks_like_pdf_source(text: object) -> bool:
    """True when a string is PDF file syntax rather than document text."""
    if not isinstance(text, str):
        return False
    if "%PDF-" in text[:_MAGIC_WINDOW]:
        return True
    head = text[:200_000]
    return "endobj" in head and "endstream" in head and "startxref" in text[-4096:]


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
    env = {k: v for k, v in os.environ.items() if k.upper() in ("SYSTEMROOT", "PATH", "LANG", "LC_ALL", "TEMP", "TMP")}
    # JSON with ensure_ascii is at most 6 bytes per character, plus the envelope.
    cap = limits.max_chars * 6 + 4096

    slots = _worker_slots()
    if not slots.acquire(timeout=limits.max_seconds):
        return PdfResult(PdfStatus.LIMIT_EXCEEDED, limit="busy")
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
            return PdfResult(PdfStatus.MALFORMED, reason="worker_unavailable")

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
        elif size == 0 or not is_pdf_file(path):
            result = PdfResult(PdfStatus.MALFORMED, reason="not_a_pdf")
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

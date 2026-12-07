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
import subprocess  # fixed argv, no shell; see _run_worker
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Optional, Tuple, Union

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
    # This user already has the permitted number of documents being read.
    USER_BUSY = "user_busy"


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
    PdfStatus.USER_BUSY: "Another of your documents is still being read. Try again when it has finished.",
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
    PdfStatus.USER_BUSY: 429,
}
# Seconds a client is told to wait before retrying a transient outcome.
RETRY_AFTER = {PdfStatus.READER_BUSY: 5, PdfStatus.SERVICE_UNAVAILABLE: 60, PdfStatus.USER_BUSY: 5}


# limit_exceeded for a file that is not a PDF (or whose kind is not known).
FILE_LIMIT_MESSAGE = (
    "This file is larger, or expands to more data, than this service accepts, so it was not processed. "
    "Reduce its size or split it and upload the parts separately."
)
_SIZE_LIMITS = ("file_size", "expanded_size")


def user_message(status: PdfStatus, limit: Optional[str] = None, group: Optional[str] = None) -> str:
    if status is PdfStatus.LIMIT_EXCEEDED and (
            group not in (None, "pdf") or (group is None and limit in _SIZE_LIMITS)):
        return FILE_LIMIT_MESSAGE
    return USER_MESSAGES.get(status, "")


class DocumentExtractionError(Exception):
    """A document could not be turned into text, for a known, reportable reason.

    Carries the status, the fixed message to show the user (no path, no file
    name, no parser text), a machine code and the HTTP status a route should
    answer with. Routes catch this before their generic handler, so these
    outcomes are never a 500.
    """

    def __init__(self, status: PdfStatus, limit: Optional[str] = None, *, group: Optional[str] = None):
        self.status = status
        self.limit = limit
        # Which kind of file the limit belongs to: pdf | text | office | image | other.
        self.group = group
        self.user_message = user_message(status, limit, group)
        self.code = "DOCUMENT_" + status.value.upper()
        self.http_status = HTTP_STATUS.get(status, 422)
        # Transient: says nothing about the document, so the caller must not
        # record the document as failed.
        self.transient = status in RETRY_AFTER
        self.retry_after = RETRY_AFTER.get(status)
        super().__init__(f"document extraction: {status.value}")

    def details(self) -> dict:
        """Structured, non-sensitive fields for the error body: which limit
        was exceeded and its configured value, so a client can say "over 25 MB"
        without hard-coding it. Empty for every status but limit_exceeded."""
        if self.status is not PdfStatus.LIMIT_EXCEEDED or not self.limit:
            return {}
        out: dict = {"limit": self.limit}
        try:
            if self.limit == "file_size":
                group = self.group or "other"
                out.update(limit_value=_GROUP_LIMIT[group](), limit_unit="bytes", file_type_group=group)
            elif self.limit == "expanded_size":
                out.update(limit_value=office_max_expanded_bytes(), limit_unit="bytes",
                           file_type_group=self.group or "office")
            elif self.limit == "pages":
                out.update(limit_value=current_limits().max_pages, limit_unit="pages")
            elif self.limit == "time":
                out.update(limit_value=current_limits().max_seconds, limit_unit="seconds")
        except Exception:  # noqa: BLE001 - the answer is still correct without the number
            pass
        return out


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
    return _starts_as_pdf(head)


def _starts_as_pdf(head: bytes) -> bool:
    for bom in (b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff"):
        if head.startswith(bom):
            head = head[len(bom):]
            break
    return head[:_MAGIC_WINDOW].lstrip(b" \t\r\n\x0c\x00").startswith(_PDF_MAGIC)


def _has_pdf_header(path: Union[str, os.PathLike]) -> bool:
    """A file declared as a PDF is handed to the parser when the marker is in
    its first bytes (parsers tolerate a little leading junk)."""
    try:
        with open(path, "rb") as handle:
            return _PDF_MAGIC in handle.read(_MAGIC_WINDOW)
    except OSError:
        return False


_PDF_STRUCTURE = ("endobj", "startxref", "%%EOF")
# C0 controls other than tab, LF, VT, FF, CR, plus DEL. Text files do not
# contain them; compressed or binary data almost always does.
# Both classes are written as raw strings with explicit escapes, so the
# pattern text itself says which code points are meant: 0x00-0x08, 0x0E-0x1F
# and 0x7F. BINARY_CODE_POINTS is the same set, spelled out, for the tests.
BINARY_CODE_POINTS = frozenset(range(0x00, 0x09)) | frozenset(range(0x0E, 0x20)) | frozenset({0x7F})
_BINARY_BYTES = re.compile(rb"[\x00-\x08\x0e-\x1f\x7f]")
_BINARY_CHARS = re.compile(r"[\x00-\x08\x0e-\x1f\x7f]")


# An object definition is "<number> <white space> <number> <white space> obj",
# the first number not glued to a letter or digit before it and "obj" not
# followed by a letter. It is looked for in the REVERSED content, where the
# pattern begins with the literal keyword:
#
#   * a match attempt can only begin where "jbo" occurs, so runs of digits or
#     white space elsewhere in the input are never examined at all;
#   * from there the four classes (white space, digits, white space, digits)
#     alternate and never overlap, so each attempt reads forward once;
#   * attempts begin at different keywords and stop at the first character
#     that fits no class, so no part of the input is read by more than a
#     constant number of attempts.
#
# Time is therefore linear in the length of the input, whatever it contains.
_PDF_OBJECT_REVERSED = re.compile(r"(?<![A-Za-z])jbo\s+[0-9]+\s+[0-9]+(?![0-9A-Za-z])")
_PDF_OBJECT_REVERSED_BYTES = re.compile(rb"(?<![A-Za-z])jbo\s+[0-9]+\s+[0-9]+(?![0-9A-Za-z])")


def _has_pdf_object(value) -> bool:
    """True when `value` (str or bytes) contains an object definition."""
    if isinstance(value, str):
        if "obj" not in value:
            return False
        return _PDF_OBJECT_REVERSED.search(value[::-1]) is not None
    if b"obj" not in value:
        return False
    return _PDF_OBJECT_REVERSED_BYTES.search(value[::-1]) is not None


def _bytes_contain_pdf(data: bytes) -> bool:
    """The same test as looks_like_pdf_source, on the raw bytes, so that no
    choice of text encoding can hide file syntax from it."""
    if _PDF_MAGIC not in data or not _has_pdf_object(data):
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
    if not _has_pdf_object(text):
        return False
    return any(token in text for token in _PDF_STRUCTURE)


# ── One source of truth for size limits, used at upload and at processing ───

_TYPE_GROUPS = {
    "pdf": "pdf",
    "txt": "text", "csv": "text",
    "docx": "office", "doc": "office", "xlsx": "office", "xls": "office",
    "png": "image", "jpg": "image", "jpeg": "image", "tiff": "image", "bmp": "image",
}


def _setting_bytes(name: str, default: int) -> int:
    try:
        from app.core.config import settings
        value = int(getattr(settings, name, default))
    except Exception:  # noqa: BLE001
        value = default
    return value if value > 0 else default


def _upload_cap() -> int:
    return _setting_bytes("DOCUMENT_MAX_UPLOAD_BYTES", 50 * 1024 * 1024)


def _pdf_max_bytes() -> int:
    return min(_setting_bytes("PDF_MAX_FILE_BYTES", 25 * 1024 * 1024), _upload_cap())


def _text_max_bytes() -> int:
    return min(_setting_bytes("TEXT_MAX_FILE_BYTES", 25 * 1024 * 1024), _upload_cap())


_GROUP_LIMIT = {
    "pdf": _pdf_max_bytes,
    "text": _text_max_bytes,
    "office": _upload_cap,
    "image": _upload_cap,
    "other": _upload_cap,
}


# DOCX and XLSX are zip archives. The sum of the sizes their entries expand
# to is checked before anything is read, so a small upload cannot expand
# without bound. The ceiling is this multiple of the upload limit.
OFFICE_MAX_EXPANSION_FACTOR = 4


def office_max_expanded_bytes() -> int:
    return _upload_cap() * OFFICE_MAX_EXPANSION_FACTOR


def check_office_archive(path: Union[str, os.PathLike]) -> None:
    """Raise DocumentExtractionError(limit_exceeded, expanded_size) when the
    entries of a DOCX/XLSX archive declare more uncompressed data than
    allowed. A file that is not a zip archive (legacy .doc/.xls, or damaged)
    is left to the reader, as before."""
    try:
        size = os.path.getsize(path)
    except OSError:
        return
    _check_archive(path, size)


def check_office_archive_bytes(data: bytes) -> None:
    """The same check for a DOCX/XLSX held in memory."""
    import io

    _check_archive(io.BytesIO(data), len(data))


def _check_archive(source, size: int) -> None:
    import zipfile

    try:
        if size > _upload_cap():
            raise DocumentExtractionError(PdfStatus.LIMIT_EXCEEDED, "file_size", group="office")
        if not zipfile.is_zipfile(source):
            return
        if hasattr(source, "seek"):
            source.seek(0)
        with zipfile.ZipFile(source) as archive:
            total = 0
            limit = office_max_expanded_bytes()
            for info in archive.infolist():
                total += max(int(info.file_size), 0)
                if total > limit:
                    raise DocumentExtractionError(PdfStatus.LIMIT_EXCEEDED, "expanded_size", group="office")
    except (OSError, zipfile.BadZipFile):
        return


def file_type_group(file_type: Optional[str], head: bytes = b"") -> str:
    """pdf | text | office | image | other. Content that begins as a PDF is a
    PDF whatever it is called, as everywhere else in this module."""
    if _starts_as_pdf(head):
        return "pdf"
    return _TYPE_GROUPS.get((file_type or "").lower().lstrip("."), "other")


def max_bytes_for(group: str) -> int:
    return _GROUP_LIMIT.get(group, _upload_cap)()


def check_upload_size(file_type: Optional[str], size: int, head: bytes = b"") -> str:
    """Refuse at upload what processing would refuse for size. Returns the
    type group; raises DocumentExtractionError(limit_exceeded, file_size)."""
    group = file_type_group(file_type, head)
    if size > max_bytes_for(group):
        raise DocumentExtractionError(PdfStatus.LIMIT_EXCEEDED, "file_size", group=group)
    return group


# ── Text and CSV: strict decoding ───────────────────────────────────────────

# Windows-1252 leaves these five byte values undefined.
_CP1252_UNDEFINED = re.compile(rb"[\x81\x8d\x8f\x90\x9d]")
# More than four high bytes in a row, unless it is one byte repeated (a rule
# of dashes or bullets is ordinary; five different high bytes are not).
_HIGH_RUN = re.compile(rb"[\x80-\xff]{5,}")
# A UTF-8 multi-byte sequence. Bytes that are mostly these are damaged UTF-8,
# not Windows-1252, and reading them as Windows-1252 would give mojibake.
_UTF8_SEQUENCE = re.compile(rb"[\xc2-\xdf][\x80-\xbf]|[\xe0-\xef][\x80-\xbf]{2}|[\xf0-\xf4][\x80-\xbf]{3}")
# File signatures. Those made of printable ASCII are only meaningful at the
# start of a file; the others cannot occur in text at all.
_SIGNATURES_ANYWHERE = (b"%PDF-", b"\xff\xd8\xff", b"\x89PNG", b"PK\x03\x04", b"PK\x05\x06",
                        b"\xd0\xcf\x11\xe0", b"7z\xbc\xaf", b"\x1f\x8b\x08", b"\xfd7zXZ", b"BZh9")
_SIGNATURES_AT_START = (b"GIF87a", b"GIF89a", b"Rar!", b"RIFF", b"OggS", b"ID3", b"{\\rtf", b"%!PS",
                        b"II*", b"MM", b"BM", b"MZ", b"\x7fELF", b"fLaC", b"\xff\xfb", b"\xff\xf3")
# High characters that ordinary Western-European text uses besides letters:
# curly quotes, dashes, ellipsis, euro and pound, copyright marks, degree,
# section, guillemets, inverted marks, middle dot, bullet, no-break space,
# fractions, plus-minus, multiply, micro, ordinals, superscripts 2 and 3.
_CP1252_TEXT_SYMBOLS = frozenset(
    "\u2018\u2019\u201c\u201d\u2013\u2014\u2026\u20ac\u00a3\u00a9\u00ae\u2122\u00b0\u00a7"
    "\u00ab\u00bb\u00a1\u00bf\u00b7\u2022\u00a0\u00bd\u00bc\u00be\u00b1\u00d7\u00f7\u00b5\u00ba\u00aa\u00b2\u00b3"
)
CP1252_MAX_HIGH_RATIO = 0.30        # share of bytes >= 0x80
CP1252_MIN_ASCII_TEXT_RATIO = 0.60  # share of bytes that are printable ASCII, tab, CR or LF
CP1252_MIN_TEXTLIKE_HIGH = 0.90     # share of high characters that are letters or the symbols above
CP1252_MIN_LETTERS_IN_WORDS = 0.80  # share of high letters that touch another letter
CP1252_MAX_UTF8_SHAPED = 0.50       # share of high bytes inside valid UTF-8 sequences
# UTF-8 encodings of the characters Western-European text actually uses:
# U+00A0-U+00FF (accented letters, symbols), general punctuation U+2010-U+203A
# (curly quotes, dashes, ellipsis, bullet), the euro sign and the trade mark
# sign. Read as Windows-1252 these byte pairs and triples are "A-tilde" or
# "A-circumflex" followed by a symbol, or "a-circumflex, euro, symbol":
# combinations genuine Windows-1252 text does not contain. One occurrence
# means the content is UTF-8 (whole, mixed or damaged), not Windows-1252.
_UTF8_WESTERN = re.compile(rb"\xc2[\xa0-\xbf]|\xc3[\x80-\xbf]|\xe2[\x80-\x8b][\x80-\xbf]|\xef\xbb\xbf")


def _cp1252_text(data: bytes, as_csv: bool) -> Optional[str]:
    """The text of `data` read as Windows-1252, or None when it does not pass
    every check. Called only for bytes that are not valid UTF-8.

    Why each check: Windows-1252 assigns a character to all but five byte
    values, so decoding alone proves nothing. Real Western-European text is
    mostly ASCII with single accented letters inside words and a few
    typographic symbols; compressed or binary data is not. Measured on
    ordinary French, German and Spanish prose the high-byte share is under
    10 %, runs of high bytes are 1 or 2 long, and accented letters sit next to
    other letters. The bounds below leave a wide margin on the text side.

    Known limit: these checks cannot tell Windows-1252 from another
    single-byte encoding (Windows-1250, Latin-9, Mac Roman). Such a file
    can pass and read with some wrong letters. TEXT_LEGACY_CP1252_ENABLED
    turns this path off.
    """
    # Control bytes were already refused by the caller (same rule as UTF-8:
    # only tab, LF, VT, FF and CR are accepted below 0x20).
    if not data or _BINARY_BYTES.search(data) or _CP1252_UNDEFINED.search(data):
        return None
    if any(sig in data for sig in _SIGNATURES_ANYWHERE) or data.startswith(_SIGNATURES_AT_START):
        return None
    high = sum(1 for b in data if b >= 0x80)
    if high == 0 or high > len(data) * CP1252_MAX_HIGH_RATIO:
        return None
    if (len(data) - high) < len(data) * CP1252_MIN_ASCII_TEXT_RATIO:
        return None
    if any(len(set(run.group())) > 1 for run in _HIGH_RUN.finditer(data)):
        return None
    # Mixed or damaged UTF-8 is not Windows-1252: reading it as such would
    # return wrong characters. (A lone UTF-8 lead byte cannot be used as the
    # test by itself: every accented Windows-1252 letter IS a UTF-8 lead byte
    # followed by ASCII, so that rule would refuse all genuine text.)
    if _UTF8_WESTERN.search(data):
        return None
    utf8_shaped = sum(len(m.group()) for m in _UTF8_SEQUENCE.finditer(data))
    if utf8_shaped > high * CP1252_MAX_UTF8_SHAPED:
        return None
    try:
        text = data.decode("cp1252")
    except UnicodeError:
        return None
    textlike = letters = in_words = 0
    last = len(text) - 1
    for i, ch in enumerate(text):
        if ch < "\x80":
            continue
        if ch in _CP1252_TEXT_SYMBOLS:
            textlike += 1
        elif ch.isalpha():
            # An accented CAPITAL directly after a lower-case letter is the
            # shape a cut-off UTF-8 character takes ("caf" + 0xC3), not a
            # shape words have.
            if ch.isupper() and i > 0 and text[i - 1].islower():
                return None
            textlike += 1
            letters += 1
            if (i > 0 and text[i - 1].isalpha()) or (i < last and text[i + 1].isalpha()):
                in_words += 1
    if textlike < high * CP1252_MIN_TEXTLIKE_HIGH:
        return None
    if letters and in_words < letters * CP1252_MIN_LETTERS_IN_WORDS:
        return None
    if as_csv and not _csv_is_consistent(text):
        return None
    return text


def _csv_is_consistent(text: str) -> bool:
    """The text parses as CSV. (Equal column counts are not required: real
    exports carry title and total rows, and the same file must not behave
    differently only because of its encoding.)"""
    import csv
    import io

    try:
        rows = 0
        for row in csv.reader(io.StringIO(text, newline="")):
            rows += 1 if row else 0
        return rows > 0
    except csv.Error:
        return False


def decode_text_detailed(data: bytes, *, as_csv: bool = False) -> Tuple[str, str]:
    """Decode the bytes of a text upload. Returns (text, decoding) where
    decoding is "utf-8", "utf-16" or "cp1252"; raises DocumentExtractionError.

    The WHOLE content is checked, not a prefix. Order: PDF syntax anywhere in
    the raw bytes refuses; UTF-16 only with a byte-order mark; then strict
    UTF-8; then, only if that fails, Windows-1252 under the checks in
    _cp1252_text. There is no decode that cannot fail: content that is not
    text is refused as `unsupported_content`, never returned.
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
        decoding = "utf-16"
    else:
        if _BINARY_BYTES.search(data):
            raise refuse
        try:
            text = data.decode("utf-8-sig")
            decoding = "utf-8"
        except UnicodeError:
            text = _cp1252_text(data, as_csv) if _legacy_text_enabled() else None
            if text is None:
                raise refuse
            decoding = "cp1252"
    if looks_like_pdf_source(text):
        raise refuse
    return text, decoding


def decode_text_strict(data: bytes, *, as_csv: bool = False) -> str:
    return decode_text_detailed(data, as_csv=as_csv)[0]


def read_text_detailed(path: Union[str, os.PathLike], *, as_csv: bool = False) -> Tuple[str, str]:
    """Read a text upload from disk through decode_text_detailed, size-bounded."""
    cap = _text_max_bytes()
    try:
        if os.path.getsize(path) > cap:
            raise DocumentExtractionError(PdfStatus.LIMIT_EXCEEDED, "file_size", group="text")
        chunks, total = [], 0
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > cap:
                    raise DocumentExtractionError(PdfStatus.LIMIT_EXCEEDED, "file_size", group="text")
                chunks.append(chunk)
    except OSError:
        raise DocumentExtractionError(PdfStatus.UNSUPPORTED_CONTENT)
    text, decoding = decode_text_detailed(b"".join(chunks), as_csv=as_csv)
    # The decoding used is recorded; the content never is.
    logger.info("text decoded as %s (chars=%s)", decoding, len(text))
    return text, decoding


def read_text_strict(path: Union[str, os.PathLike], *, as_csv: bool = False) -> str:
    return read_text_detailed(path, as_csv=as_csv)[0]


def _legacy_text_enabled() -> bool:
    """Windows-1252 reading is on only when the setting is exactly True.
    Off by default, and off if settings cannot be read (UTF-8 / UTF-16 only)."""
    try:
        from app.core.config import settings
        return getattr(settings, "TEXT_LEGACY_CP1252_ENABLED", False) is True
    except Exception:  # noqa: BLE001
        return False


# Longest a PDF read waits for a free parser slot before it is answered
# `reader_busy` (503, retryable). Never longer than the parse time limit.
PDF_SLOT_WAIT_SECONDS = 3.0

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
    # JSON with ensure_ascii is at most 12 bytes per character (a character beyond
    # the BMP is written as two six-byte escapes), plus the envelope.
    cap = limits.max_chars * 12 + 4096

    slots = _worker_slots()
    # A short wait: the caller holds a thread while it waits, and the answer
    # for "no free slot" is already a retryable one.
    if not slots.acquire(timeout=min(limits.max_seconds, PDF_SLOT_WAIT_SECONDS)):
        return PdfResult(PdfStatus.READER_BUSY)
    try:
        try:
            proc = subprocess.Popen(  # list argv, no shell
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
        try:
            reader.start()
        except RuntimeError:                # no thread to be had: do not leave the child
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            proc.stdout.close()
            logger.error("pdf text reader thread could not be started")
            return PdfResult(PdfStatus.SERVICE_UNAVAILABLE, reason="worker_unavailable")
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
        done = subprocess.run(  # list argv, no shell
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


# Per-user cap on parses in flight. In-process state: it holds per worker
# process, so a deployment with N worker processes allows up to N times the
# configured number per user. It is never the only control: the global slot
# limit and the time limit still apply.
_user_lock = threading.Lock()
_user_inflight: dict = {}


def _per_user_cap() -> int:
    try:
        from app.core.config import settings
        value = int(getattr(settings, "PDF_MAX_CONCURRENT_PER_USER", 1))
    except Exception:  # noqa: BLE001
        value = 1
    return value if value > 0 else 1


UNATTRIBUTED_USER = "unattributed"


def _user_enter(user_key: Optional[str]) -> bool:
    user_key = user_key or UNATTRIBUTED_USER
    with _user_lock:
        current = _user_inflight.get(user_key, 0)
        if current >= _per_user_cap():
            return False
        _user_inflight[user_key] = current + 1
        return True


def _user_leave(user_key: Optional[str]) -> None:
    user_key = user_key or UNATTRIBUTED_USER
    with _user_lock:
        current = _user_inflight.get(user_key, 0) - 1
        if current > 0:
            _user_inflight[user_key] = current
        else:
            _user_inflight.pop(user_key, None)


def extract_pdf_text(path: Union[str, os.PathLike], limits: Optional[PdfLimits] = None, *,
                     user_key: Optional[str] = None) -> PdfResult:
    """Extract the text layer of a local PDF. Blocking; never raises.

    `user_key` identifies whose request this is, for the per-user cap: a user
    at the cap is answered `user_busy` at once, without waiting for a slot.
    A caller that passes no key is not exempt: all such calls share one key
    (UNATTRIBUTED_USER), so together they are capped like a single user.
    """
    try:
        limits = limits or current_limits()
        path = os.fspath(path)
        try:
            size = os.path.getsize(path)
        except OSError:
            return PdfResult(PdfStatus.MALFORMED, reason="unreadable")
        if size > min(limits.max_file_bytes, _upload_cap()):
            result = PdfResult(PdfStatus.LIMIT_EXCEEDED, limit="file_size")
        elif size == 0 or not _has_pdf_header(path):
            result = PdfResult(PdfStatus.MALFORMED, reason="not_a_pdf")
        elif not worker_ready():
            result = PdfResult(PdfStatus.SERVICE_UNAVAILABLE, reason="worker_self_test")
        elif not _user_enter(user_key):
            result = PdfResult(PdfStatus.USER_BUSY)
        else:
            try:
                result = _run_worker(path, limits)
            finally:
                _user_leave(user_key)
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

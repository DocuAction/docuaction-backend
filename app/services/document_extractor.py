"""
Document Text Extraction Service
Properly reads text from PDF, DOCX, XLSX, TXT, CSV, and images.
Updated: Claude Vision API for image OCR and scanned PDF OCR.
"""
import os
import asyncio
import base64
import logging
from pathlib import Path
from typing import Optional

from app.services.pdf_text import (
    DocumentExtractionError,
    PdfStatus,
    external_ocr_enabled,
    check_office_archive,
    check_upload_size,
    extract_pdf_text,
    is_pdf_file,
    looks_like_pdf_source,
    read_text_detailed,
)

logger = logging.getLogger("docuaction.extractor")

# Model the provider-based OCR path calls. Recorded in the transfer audit event.
OCR_MODEL = "claude-sonnet-4-20250514"


def extraction_error_response(exc: DocumentExtractionError, document_id=None):
    """The response a route returns for a DocumentExtractionError.

    Standard error body: {"error": <fixed user message>, "code": DOCUMENT_...,
    "request_id"}. Built here rather than raised, because the application's
    handler replaces every 5xx body with a generic one and the two retryable
    outcomes (reader busy, reader unavailable) are 503s that must keep their
    own message, code and Retry-After. A retryable answer also carries
    `retry_after_seconds` in the body (a browser client on another origin
    cannot read the header) and, when the caller has one, the `document_id`
    to retry with.
    """
    from app.core.error_handler import create_error_response

    headers = None
    extra = dict(exc.details())
    if exc.retry_after:
        headers = {"Retry-After": str(exc.retry_after)}
        extra["retry_after_seconds"] = exc.retry_after
        if document_id is not None:
            extra["document_id"] = str(document_id)
        logger.warning(f"Document reader not available: {exc.code} (http {exc.http_status})")
    return create_error_response(exc.http_status, exc.user_message, exc.code, extra=extra or None, headers=headers)


def make_transfer_audit(db, user, doc):
    """Audit hook for the provider-based OCR path.

    A document is sent to the external provider only when the switch is on AND
    the caller supplied this hook; the event is written and committed BEFORE
    the transfer. It records identifiers and sizes, never the file name or
    any content.
    """
    async def _audit(*, kind: str, size_bytes: int, sha256: str) -> None:
        from app.core.config import settings
        from app.services.audit import log_audit_event

        await log_audit_event(
            db,
            user=user,
            action="document.external_ocr_transfer",
            resource_type="document",
            resource_id=str(getattr(doc, "id", "")),
            result="initiated",
            details={
                "kind": kind,
                "bytes": size_bytes,
                "sha256": sha256,
                "provider": getattr(settings, "AI_PROVIDER", "unknown"),
                "model": OCR_MODEL,
                "masked": False,
            },
        )
        await db.commit()

    return _audit


def _ocr_permitted(transfer_audit) -> bool:
    return transfer_audit is not None and external_ocr_enabled()


async def _record_transfer(transfer_audit, kind: str, data: bytes) -> None:
    """Refuse unless permitted; write the audit event before anything is sent."""
    if not _ocr_permitted(transfer_audit):
        raise DocumentExtractionError(PdfStatus.OCR_DISABLED)
    import hashlib

    await transfer_audit(kind=kind, size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
    logger.warning("External OCR transfer: kind=%s bytes=%d", kind, len(data))


async def extract_text(file_path: str, file_type: str = None, *, transfer_audit=None,
                       user_key: Optional[str] = None) -> str:
    """
    Extract readable text from any supported document type.
    Supported: PDF, DOCX, XLSX, XLS, CSV, TXT, PNG, JPG, JPEG, TIFF, BMP

    Returns document text, or raises DocumentExtractionError with a typed
    status. Nothing is sent to an external provider unless
    DOCUMENT_EXTERNAL_OCR_ENABLED is on and `transfer_audit` (see
    make_transfer_audit) is supplied.
    """
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"File not found: {file_path}")

    if not file_type:
        file_type = path.suffix.lower().replace(".", "")
    file_type = file_type.lower()

    logger.info(f"Extracting text from: {path.name} (type: {file_type})")

    # A file whose own bytes say it is a PDF is handled as a PDF whatever its
    # name or declared type says, so PDF syntax can never be read as "text".
    if file_type != "pdf" and is_pdf_file(path):
        logger.warning("File declared as %s is a PDF by content; handling as PDF", file_type)
        file_type = "pdf"

    try:
        if file_type == "pdf":
            return await _read_pdf(path, transfer_audit, user_key)
        elif file_type in ("png", "jpg", "jpeg", "tiff", "bmp"):
            return await _read_image(path, file_type, transfer_audit)
        # The text and CSV readers check and decode the whole file in Python.
        # Like the PDF read, that runs in a worker thread so the event loop
        # keeps serving other requests meanwhile.
        elif file_type == "txt":
            text = await asyncio.to_thread(_read_txt, path)
        elif file_type == "csv":
            text = await asyncio.to_thread(_read_csv, path)
        # Word and Excel files: the archive's expanded size is checked first,
        # and both the check and the read run in a worker thread.
        elif file_type in ("docx", "doc"):
            await asyncio.to_thread(check_office_archive, path)
            text = await asyncio.to_thread(_read_docx, path)
        elif file_type in ("xlsx", "xls"):
            await asyncio.to_thread(check_office_archive, path)
            text = await asyncio.to_thread(_read_xlsx, path)
        else:
            # Not a type this service reads. It is never decoded as text.
            raise DocumentExtractionError(PdfStatus.UNSUPPORTED_CONTENT)
        # Last check before any caller sees it: whatever reader produced this,
        # file syntax is not document text and goes no further.
        if looks_like_pdf_source(text):
            raise DocumentExtractionError(PdfStatus.UNSUPPORTED_CONTENT)
        return text
    except DocumentExtractionError as e:
        logger.info("Text extraction outcome for %s: %s", path.name, e.status.value)
        raise
    except Exception as e:
        logger.error(f"Text extraction failed for {path.name}: {e}")
        raise


# ═══════════════════════════════════════════════════════
# CLAUDE VISION OCR — used for images AND scanned PDFs
# ═══════════════════════════════════════════════════════

async def _ocr_with_claude_vision(image_data: bytes, media_type: str, source_name: str = "document",
                                  transfer_audit=None, audited: bool = False) -> str:
    """
    Send an image to Claude Vision API and extract all text.
    Works for: JPG, PNG, scanned PDFs (converted to images), TIFF, BMP.

    Sends the image to the external AI provider. Refused unless
    DOCUMENT_EXTERNAL_OCR_ENABLED is on.
    """
    if not _ocr_permitted(transfer_audit):
        raise DocumentExtractionError(PdfStatus.OCR_DISABLED)
    if not audited:
        await _record_transfer(transfer_audit, "image", image_data)
    try:
        import anthropic
        from app.core.config import settings

        api_key = settings.ANTHROPIC_API_KEY
        if not api_key:
            logger.error("ANTHROPIC_API_KEY not set — cannot do OCR")
            raise DocumentExtractionError(PdfStatus.NO_EXTRACTABLE_TEXT)

        client = anthropic.Anthropic(api_key=api_key)

        # Encode image to base64
        b64_image = base64.b64encode(image_data).decode("utf-8")

        # Map file types to media types Claude accepts
        media_map = {
            "jpg": "image/jpeg",
            "jpeg": "image/jpeg",
            "png": "image/png",
            "gif": "image/gif",
            "webp": "image/webp",
            "tiff": "image/png",  # Will be converted
            "bmp": "image/png",   # Will be converted
        }
        claude_media = media_map.get(media_type, "image/jpeg")

        logger.info(f"Sending {source_name} to Claude Vision for OCR ({len(image_data)} bytes, {claude_media})")

        response = client.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=4096,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": claude_media,
                                "data": b64_image,
                            },
                        },
                        {
                            "type": "text",
                            "text": "Extract ALL text from this image. Include every word, number, heading, label, and caption you can see. Preserve the structure — use headings, paragraphs, and line breaks as they appear in the document. If there are tables, format them with | separators. If there are handwritten notes, do your best to read them. Output ONLY the extracted text, nothing else."
                        },
                    ],
                }
            ],
        )

        # Extract text from response
        text = ""
        for block in response.content:
            if hasattr(block, "text"):
                text += block.text

        if text and len(text.strip()) > 10:
            logger.info(f"Claude Vision OCR: {len(text.split())} words extracted from {source_name}")
            return text.strip()
        else:
            logger.warning(f"Claude Vision returned minimal text for {source_name}")
            raise DocumentExtractionError(PdfStatus.NO_EXTRACTABLE_TEXT)

    except DocumentExtractionError:
        raise
    except ImportError:
        logger.error("anthropic package not installed")
        raise DocumentExtractionError(PdfStatus.NO_EXTRACTABLE_TEXT)
    except Exception as e:
        # Never returned as "text": a failure message must not become document content.
        logger.error(f"Claude Vision OCR failed for {source_name}: {type(e).__name__}")
        raise DocumentExtractionError(PdfStatus.NO_EXTRACTABLE_TEXT)


# ═══════════════════════════════════════════════════════
# FILE TYPE READERS
# ═══════════════════════════════════════════════════════

def _read_txt(path: Path) -> str:
    """Read a plain text file. The whole file is checked and decoded strictly
    (see pdf_text.decode_text_strict); content that is not text is refused."""
    text, decoding = read_text_detailed(path)
    logger.info(f"TXT: {len(text.split())} words extracted (decoding={decoding})")
    return text


def _read_csv(path: Path) -> str:
    """Read a CSV file as structured text, under the same strict text checks."""
    import csv
    import io

    rows = []
    try:
        raw, decoding = read_text_detailed(path, as_csv=True)
        for i, row in enumerate(csv.reader(io.StringIO(raw, newline=""))):
            if i == 0:
                rows.append("HEADERS: " + " | ".join(row))
            else:
                rows.append(" | ".join(row))
            if i > 500:
                rows.append(f"... (truncated, {i}+ rows)")
                break
    except csv.Error:
        # Not parseable as CSV (for example one field larger than the parser allows).
        raise DocumentExtractionError(PdfStatus.UNSUPPORTED_CONTENT)
    text = "\n".join(rows)
    logger.info(f"CSV: {len(rows)} rows, {len(text.split())} words extracted (decoding={decoding})")
    return text


async def _read_pdf(path: Path, transfer_audit=None, user_key: Optional[str] = None) -> str:
    """Read a PDF's text layer locally (pypdf, in a limited child process).

    Returns the text, or raises DocumentExtractionError carrying the status:
    no_extractable_text, encrypted, malformed or limit_exceeded. The file is
    never returned as raw bytes and, unless DOCUMENT_EXTERNAL_OCR_ENABLED is
    on and an audit hook was supplied, never leaves this host.
    """
    result = await asyncio.to_thread(extract_pdf_text, path, None, user_key=user_key)

    if result.ok:
        text = result.text
        word_count = len(text.split())
        logger.info(f"PDF: {result.pages} pages, {word_count} words extracted")
        # Optional, off by default: a very short text layer may be a scan.
        if word_count < 50 and _ocr_permitted(transfer_audit):
            try:
                ocr_text = await _ocr_pdf_with_vision(path, transfer_audit)
            except DocumentExtractionError:
                ocr_text = ""
            if ocr_text and len(ocr_text.split()) > word_count:
                return ocr_text
        return text

    if result.status is PdfStatus.NO_EXTRACTABLE_TEXT and _ocr_permitted(transfer_audit):
        return await _ocr_pdf_with_vision(path, transfer_audit)

    raise DocumentExtractionError(result.status, result.limit, group="pdf")


async def _ocr_pdf_with_vision(path: Path, transfer_audit=None) -> str:
    """Convert PDF pages to images and OCR with Claude Vision.

    Sends the document to the external AI provider. Refused unless
    DOCUMENT_EXTERNAL_OCR_ENABLED is on; callers check the switch first and
    this check is the second line of defence.
    """
    if not _ocr_permitted(transfer_audit):
        raise DocumentExtractionError(PdfStatus.OCR_DISABLED)
    pdf_bytes = path.read_bytes()
    # Check file size — Claude accepts up to ~30MB base64
    if len(pdf_bytes) > 20 * 1024 * 1024:
        raise DocumentExtractionError(PdfStatus.LIMIT_EXCEEDED, "file_size")
    # One audit event for the document, written before any page or byte is sent.
    await _record_transfer(transfer_audit, "pdf", pdf_bytes)
    try:
        # Try using pdf2image (requires poppler)
        from pdf2image import convert_from_path
        import io

        images = convert_from_path(str(path), first_page=1, last_page=5, dpi=200)
        all_text = []

        for i, img in enumerate(images):
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            img_bytes = buf.getvalue()

            try:
                page_text = await _ocr_with_claude_vision(
                    img_bytes, "png", f"PDF page {i+1}", transfer_audit, audited=True)
            except DocumentExtractionError as page_error:
                if page_error.status is PdfStatus.OCR_DISABLED:
                    raise
                page_text = ""
            if page_text:
                all_text.append(f"[Page {i+1}]\n{page_text}")

        if all_text:
            return "\n\n".join(all_text)

    except ImportError:
        logger.info("pdf2image not installed — sending entire PDF as document to Claude")

    # Fallback: send the raw PDF bytes to Claude as a document
    try:
        import anthropic
        from app.core.config import settings

        api_key = settings.ANTHROPIC_API_KEY
        if not api_key:
            raise DocumentExtractionError(PdfStatus.NO_EXTRACTABLE_TEXT)

        client = anthropic.Anthropic(api_key=api_key)
        b64_pdf = base64.b64encode(pdf_bytes).decode("utf-8")

        logger.info(f"Sending entire PDF to Claude as document ({len(pdf_bytes)} bytes)")

        response = client.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=4096,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "document",
                            "source": {
                                "type": "base64",
                                "media_type": "application/pdf",
                                "data": b64_pdf,
                            },
                        },
                        {
                            "type": "text",
                            "text": "Extract ALL text from this PDF document. Include every word, number, heading, label, table, and caption. Preserve structure with headings and paragraphs. For tables, use | separators. Output ONLY the extracted text."
                        },
                    ],
                }
            ],
        )

        text = ""
        for block in response.content:
            if hasattr(block, "text"):
                text += block.text

        if text and len(text.strip()) > 10:
            logger.info(f"Claude PDF OCR: {len(text.split())} words extracted")
            return text.strip()

    except DocumentExtractionError:
        raise
    except Exception as e:
        logger.error(f"PDF Vision OCR failed: {type(e).__name__}")

    raise DocumentExtractionError(PdfStatus.NO_EXTRACTABLE_TEXT)


def _read_docx(path: Path) -> str:
    """Read Word documents using python-docx."""
    try:
        from docx import Document
        doc = Document(str(path))
        parts = []

        for para in doc.paragraphs:
            text = para.text.strip()
            if text:
                if para.style and para.style.name and "Heading" in para.style.name:
                    parts.append(f"\n## {text}\n")
                else:
                    parts.append(text)

        for table_idx, table in enumerate(doc.tables):
            parts.append(f"\n[Table {table_idx + 1}]")
            for row in table.rows:
                cells = [cell.text.strip() for cell in row.cells]
                parts.append(" | ".join(cells))

        text = "\n".join(parts)
        logger.info(f"DOCX: {len(doc.paragraphs)} paragraphs, {len(doc.tables)} tables, {len(text.split())} words extracted")
        return text
    except ImportError:
        # A missing parser is a deployment fault. The file is never decoded as text instead.
        logger.error("python-docx not installed")
        raise


def _read_xlsx(path: Path) -> str:
    """Read Excel files using openpyxl."""
    try:
        from openpyxl import load_workbook
        wb = load_workbook(str(path), read_only=True, data_only=True)
        parts = []

        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            parts.append(f"\n[Sheet: {sheet_name}]")
            row_count = 0
            for row in ws.iter_rows(values_only=True):
                cells = [str(cell) if cell is not None else "" for cell in row]
                if any(c.strip() for c in cells):
                    parts.append(" | ".join(cells))
                    row_count += 1
                if row_count > 500:
                    parts.append("... (truncated)")
                    break
        wb.close()
        text = "\n".join(parts)
        logger.info(f"XLSX: {len(wb.sheetnames)} sheets, {len(text.split())} words extracted")
        return text
    except ImportError:
        logger.error("openpyxl not installed")
        raise


async def _read_image(path: Path, file_type: str, transfer_audit=None) -> str:
    """Read text from images using Claude Vision API (external; off by default)."""
    if not _ocr_permitted(transfer_audit):
        raise DocumentExtractionError(PdfStatus.OCR_DISABLED)
    image_bytes = path.read_bytes()

    # Check file size
    if len(image_bytes) > 20 * 1024 * 1024:
        raise DocumentExtractionError(PdfStatus.LIMIT_EXCEEDED, "file_size")

    # Convert TIFF/BMP to PNG for Claude (it only accepts JPEG, PNG, GIF, WEBP)
    if file_type in ("tiff", "bmp"):
        try:
            from PIL import Image
            import io
            img = Image.open(path)
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            image_bytes = buf.getvalue()
            file_type = "png"
            logger.info(f"Converted {file_type.upper()} to PNG for Claude Vision")
        except ImportError:
            logger.warning("Pillow not installed — sending raw image to Claude")

    return await _ocr_with_claude_vision(image_bytes, file_type, path.name, transfer_audit)

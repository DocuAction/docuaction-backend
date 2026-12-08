"""
Document Text Extraction Service
- Text PDFs → pypdf, locally, through app/services/pdf_text.py (limits, typed status)
- Scanned PDFs and images → NOT processed here: this path has no audit hook,
  so it never sends a document to an external OCR / AI provider
- DOCX → python-docx
- TXT/CSV → direct read
"""
import os
import asyncio
import logging
from pathlib import Path
from typing import Optional

from app.services.pdf_text import (
    DocumentExtractionError, PdfStatus, check_office_archive, extract_pdf_text, is_pdf_file, read_text_detailed,
    user_message,
)

logger = logging.getLogger("docuaction.document_processor")

_TEXT_SUFFIXES = (".txt", ".md", ".csv", ".tsv", ".json", ".xml", ".html")
# Non-empty rows read from one sheet; the same bound as document_extractor.
EXCEL_MAX_ROWS_PER_SHEET = 500
# Blank rows are not counted above, so the walk itself needs its own bound.
EXCEL_MAX_ROWS_SCANNED_PER_SHEET = 5000
#: cells walked per workbook; only a pathologically wide file reaches it
EXCEL_MAX_CELLS_SCANNED = 2_000_000
#: rows wider than this are written as "column=value" pairs, so gaps keep their meaning without padding
EXCEL_COMPACT_ROW_WIDTH = 512


def _refused(error: DocumentExtractionError) -> dict:
    """A typed refusal: the status and the fixed message, nothing from the file."""
    return {"text": "", "method": "failed", "pages": 0, "word_count": 0,
            "status": error.status.value, "error": error.user_message}


def extract_text(file_path: str, user_key: Optional[str] = None) -> dict:
    """
    Extract text from any document type.
    Returns: {"text": str, "method": str, "pages": int, "word_count": int}

    Blocking (a PDF is parsed in a child process; text is checked and decoded
    in Python): from async code call it through asyncio.to_thread. `user_key`
    is whose request this is, for the per-user parse cap.
    """
    ext = Path(file_path).suffix.lower()

    # A PDF by content is handled as a PDF whatever the file is called.
    if ext == ".pdf" or is_pdf_file(file_path):
        return _extract_pdf(file_path, user_key)
    elif ext in (".docx", ".doc"):
        return _extract_docx(file_path)
    elif ext in _TEXT_SUFFIXES:
        return _extract_text_file(file_path, user_key)
    elif ext in (".xlsx", ".xls"):
        return _extract_excel(file_path)
    elif ext in (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tiff", ".webp"):
        return _extract_image(file_path)
    else:
        return {"text": "", "method": "unsupported", "pages": 0, "word_count": 0, "error": f"Unsupported format: {ext}"}


def _extract_pdf(file_path: str, user_key: Optional[str] = None) -> dict:
    """Extract a PDF's text layer locally. Never sends the file anywhere.

    `status` is the PdfStatus value; `method` keeps the names callers knew
    (text_extraction, partial_extraction, failed).
    """
    result = extract_pdf_text(file_path, user_key=user_key)
    pages = result.pages

    if result.ok:
        word_count = len(result.text.split())
        method = "text_extraction" if word_count > 50 else "partial_extraction"
        logger.info(f"PDF text extraction: {word_count} words from {pages} pages")
        return {"text": result.text, "method": method, "pages": pages, "word_count": word_count,
                "status": result.status.value, "truncated": result.truncated}

    logger.info(f"PDF not extracted: status={result.status.value}")
    return {"text": "", "method": "failed", "pages": pages, "word_count": 0,
            "status": result.status.value, "error": user_message(result.status)}


def _extract_image(file_path: str) -> dict:
    """Images need OCR. This path has no audit hook, so it never calls an
    external provider; the outcome is always `ocr_disabled`."""
    return {"text": "", "method": "ocr_disabled", "pages": 1, "word_count": 0,
            "status": PdfStatus.OCR_DISABLED.value, "error": user_message(PdfStatus.OCR_DISABLED)}


def _extract_docx(file_path: str) -> dict:
    """Extract text from DOCX."""
    try:
        # The archive's expanded size is checked before anything opens it.
        check_office_archive(file_path)
        from docx import Document
        doc = Document(file_path)
        paragraphs = [p.text for p in doc.paragraphs if p.text.strip()]
        text = "\n".join(paragraphs)

        # Also extract tables
        for table in doc.tables:
            for row in table.rows:
                row_text = " | ".join(cell.text.strip() for cell in row.cells)
                text += "\n" + row_text

        return {"text": text, "method": "docx_extraction", "pages": 1, "word_count": len(text.split())}
    except DocumentExtractionError as e:
        return _refused(e)
    except Exception as e:
        logger.error(f"DOCX extraction failed: {e}")
        return {"text": "", "method": "failed", "pages": 0, "word_count": 0, "error": str(e)}


def _extract_text_file(file_path: str, user_key: Optional[str] = None) -> dict:
    """Extract text from plain text files."""
    try:
        if is_pdf_file(file_path):
            return _extract_pdf(file_path, user_key)
        text, decoding = read_text_detailed(file_path, as_csv=str(file_path).lower().endswith(".csv"))
        return {"text": text, "method": "direct_read", "pages": 1, "word_count": len(text.split()),
                "encoding": decoding}
    except DocumentExtractionError as e:
        return {"text": "", "method": "failed", "pages": 0, "word_count": 0,
                "status": e.status.value, "error": e.user_message}
    except Exception as e:
        return {"text": "", "method": "failed", "pages": 0, "word_count": 0, "error": str(e)}


def _extract_excel(file_path: str) -> dict:
    """Extract text from Excel files."""
    try:
        # The archive's expanded size is checked before anything opens it.
        check_office_archive(file_path)
        from openpyxl import load_workbook
        from openpyxl.utils import get_column_letter
        wb = load_workbook(file_path, read_only=True, data_only=True)
        text_parts = []
        truncated = False
        cells = 0

        try:
            for sheet in wb.sheetnames:
                if cells >= EXCEL_MAX_CELLS_SCANNED:
                    truncated = True            # the limit is for the whole workbook
                    break
                ws = wb[sheet]
                text_parts.append(f"--- Sheet: {sheet} ---")
                rows = 0
                # Without this, one cell in the last column pads EVERY row to 16,384 cells;
                # with it, each row ends at its own last cell.
                if hasattr(ws, "reset_dimensions"):
                    ws.reset_dimensions()
                for scanned, row in enumerate(ws.iter_rows(values_only=True)):
                    cells += len(row)
                    if cells > EXCEL_MAX_CELLS_SCANNED:
                        text_parts.append("... (truncated)")
                        truncated = True
                        break
                    if scanned >= EXCEL_MAX_ROWS_SCANNED_PER_SHEET:
                        text_parts.append("... (truncated)")
                        truncated = True
                        break
                    if len(row) > EXCEL_COMPACT_ROW_WIDTH:
                        row = [f"{get_column_letter(n)}={cell}" for n, cell in enumerate(row, 1) if cell is not None and str(cell).strip()]
                    row_text = " | ".join(str(cell) if cell is not None else "" for cell in row)
                    if not any(cell is not None and str(cell).strip() for cell in row):
                        continue            # separators alone are not content
                    if rows >= EXCEL_MAX_ROWS_PER_SHEET:
                        text_parts.append("... (truncated)")
                        truncated = True
                        break
                    text_parts.append(row_text)
                    rows += 1
            pages = len(wb.sheetnames)
        finally:
            wb.close()

        text = "\n".join(text_parts)
        return {"text": text, "method": "excel_extraction", "pages": pages, "word_count": len(text.split()),
                "truncated": truncated}
    except DocumentExtractionError as e:
        return _refused(e)
    except Exception as e:
        logger.error(f"Excel extraction failed: {e}")
        return {"text": "", "method": "failed", "pages": 0, "word_count": 0, "error": str(e)}


async def ensure_document_text(document, upload_dir: str = "./uploads") -> str:
    """
    Ensure a document has extracted text. If not, extract it.
    Call this before AI processing.
    """
    # Check if document already has text content
    existing_text = getattr(document, 'content', '') or getattr(document, 'extracted_text', '') or ''
    if existing_text and len(existing_text.split()) > 50:
        return existing_text

    # Find the file
    file_path = None
    if hasattr(document, 'file_path') and document.file_path:
        file_path = document.file_path
    elif hasattr(document, 'id'):
        # Search for file in uploads directory
        doc_dir = os.path.join(upload_dir, "documents")
        if os.path.exists(doc_dir):
            for f in os.listdir(doc_dir):
                if str(document.id) in f:
                    file_path = os.path.join(doc_dir, f)
                    break

    if not file_path or not os.path.exists(file_path):
        logger.warning(f"Document file not found for ID: {getattr(document, 'id', 'unknown')}")
        return existing_text or ""

    # Extract text. Blocking work: off the event loop.
    owner = getattr(document, "user_id", None)
    result = await asyncio.to_thread(extract_text, file_path, str(owner) if owner else None)

    if result["text"]:
        logger.info(f"Extracted {result['word_count']} words via {result['method']} from {Path(file_path).name}")
        return result["text"]
    if result.get("status") in ("user_busy", "reader_busy", "service_unavailable"):
        # Not a statement about the document: the reader could not take it
        # now. Said loudly, because the caller only receives the old text.
        logger.warning(f"Text extraction NOT ATTEMPTED (reader not available): {result['status']}")

    return existing_text or ""

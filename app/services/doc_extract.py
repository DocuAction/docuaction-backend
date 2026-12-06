"""
Document text extraction — supports PDF, DOCX, TXT files.
"""
import io


def extract_text_from_pdf(file_bytes: bytes) -> str:
    """Extract a PDF's text layer through the limited local extractor.

    Raises DocumentExtractionError (typed status) when there is no usable text.
    """
    import os
    import tempfile

    from app.services.pdf_text import DocumentExtractionError, extract_pdf_text

    fd, tmp = tempfile.mkstemp(suffix=".pdf")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(file_bytes)
        result = extract_pdf_text(tmp)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    if not result.ok:
        raise DocumentExtractionError(result.status, result.limit)
    return result.text


def _decode_text(file_bytes: bytes) -> str:
    """Decode a plain-text upload. Binary content is refused, never decoded."""
    from app.services.pdf_text import DocumentExtractionError, PdfStatus

    if b"\x00" in file_bytes[:65536]:
        raise DocumentExtractionError(PdfStatus.UNSUPPORTED_CONTENT)
    try:
        return file_bytes.decode('utf-8')
    except UnicodeDecodeError:
        return file_bytes.decode('cp1252', errors='replace')


def extract_text_from_docx(file_bytes: bytes) -> str:
    """Extract text from Word document."""
    from docx import Document
    doc = Document(io.BytesIO(file_bytes))
    text_parts = []
    for para in doc.paragraphs:
        if para.text.strip():
            text_parts.append(para.text)
    # Also extract from tables
    for table in doc.tables:
        for row in table.rows:
            row_text = " | ".join(cell.text.strip() for cell in row.cells if cell.text.strip())
            if row_text:
                text_parts.append(row_text)
    return "\n".join(text_parts)


def extract_text(file_bytes: bytes, filename: str) -> str:
    """Extract text based on file extension. A PDF by content is always a PDF."""
    from app.services.pdf_text import DocumentExtractionError, PdfStatus

    fname = filename.lower()
    if fname.endswith('.pdf') or b"%PDF-" in file_bytes[:1024]:
        return extract_text_from_pdf(file_bytes)
    elif fname.endswith('.docx'):
        return extract_text_from_docx(file_bytes)
    elif fname.endswith(('.txt', '.md', '.csv')):
        return _decode_text(file_bytes)
    else:
        # Spreadsheets and unknown types are binary here: never decoded as text.
        raise DocumentExtractionError(PdfStatus.UNSUPPORTED_CONTENT)

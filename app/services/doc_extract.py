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
        raise DocumentExtractionError(result.status, result.limit, group="pdf")
    return result.text


def extract_text_from_docx(file_bytes: bytes) -> str:
    """Extract text from a Word document (paragraphs, then table rows).

    Raises DocumentExtractionError (limit_exceeded) when the archive is larger,
    or declares more uncompressed data, than this service accepts.
    """
    from docx import Document

    from app.services.pdf_text import check_office_archive_bytes

    check_office_archive_bytes(file_bytes)
    doc = Document(io.BytesIO(file_bytes))
    text_parts = []
    for para in doc.paragraphs:
        if para.text.strip():
            text_parts.append(para.text)
    for table in doc.tables:
        for row in table.rows:
            row_text = " | ".join(cell.text.strip() for cell in row.cells if cell.text.strip())
            if row_text:
                text_parts.append(row_text)
    return "\n".join(text_parts)


def _decode_text(file_bytes: bytes, as_csv: bool = False) -> str:
    """Decode a plain-text upload strictly. Content that is not text is refused."""
    from app.services.pdf_text import decode_text_strict

    return decode_text_strict(file_bytes, as_csv=as_csv)


def extract_text(file_bytes: bytes, filename: str) -> str:
    """Extract text based on file extension. A PDF by content is always a PDF."""
    from app.services.pdf_text import DocumentExtractionError, PdfStatus

    fname = filename.lower()
    if fname.endswith('.pdf') or file_bytes.lstrip()[:5] == b"%PDF-" or b"%PDF-" in file_bytes[:1024]:
        return extract_text_from_pdf(file_bytes)
    elif fname.endswith('.docx'):
        return extract_text_from_docx(file_bytes)
    elif fname.endswith(('.txt', '.md', '.csv')):
        return _decode_text(file_bytes, as_csv=fname.endswith('.csv'))
    else:
        # Spreadsheets and unknown types are binary here: never decoded as text.
        raise DocumentExtractionError(PdfStatus.UNSUPPORTED_CONTENT)

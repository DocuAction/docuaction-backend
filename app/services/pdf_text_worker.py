"""Child-process PDF text extractor. Run as a script, never imported by the app.

    python -I pdf_text_worker.py <pdf path> <limits json>

It imports only the standard library and pypdf, reads one local file, and
writes one JSON object to stdout. It opens no network connection and writes no
file. The parent (app/services/pdf_text.py) enforces the wall-clock limit by
killing this process; this script enforces everything else:

* pypdf's own resource limits, lowered for untrusted uploads (they apply to
  this process only, so the report engine's use of pypdf is not affected);
* an address-space limit where the platform has one (Linux);
* page count, extracted characters, and a cooperative deadline between pages.

The output never contains file bytes: `text` is what pypdf's text extraction
returned, or empty.
"""

import json
import sys
import time

STATUS_TEXT = "text_extracted"
STATUS_NO_TEXT = "no_extractable_text"
STATUS_ENCRYPTED = "encrypted"
STATUS_MALFORMED = "malformed"
STATUS_LIMIT = "limit_exceeded"


def _emit(status, text="", pages=0, pages_read=0, truncated=False, limit=None, reason=None):
    out = {
        "status": status,
        "text": text,
        "pages": pages,
        "pages_read": pages_read,
        "chars": len(text),
        "truncated": truncated,
        "limit": limit,
        "reason": reason,
    }
    # ASCII-only JSON written as bytes: the pipe's encoding never matters.
    data = json.dumps(out, ensure_ascii=True).encode("ascii")
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()


def _apply_process_limits(megabytes, seconds):
    """Address-space and CPU ceilings, set by this process on itself."""
    try:
        import resource
    except ImportError:  # Windows: no rlimit; the parent's timeout still applies
        return
    if megabytes:
        limit = int(megabytes) * 1024 * 1024
        try:
            resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
        except (ValueError, OSError):
            pass
    cpu = int(seconds) + 2
    try:
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))
    except (ValueError, OSError):
        pass


def _configure_pypdf(stream_bytes, max_pages):
    import pypdf

    overwrite = getattr(pypdf, "overwrite_configuration", None)
    if overwrite is None:
        return
    wanted = {
        "maximum_declared_stream_length": stream_bytes,
        "array_based_stream_maximum_output_length": stream_bytes,
        "lzw_maximum_output_length": stream_bytes,
        "run_length_maximum_output_length": stream_bytes,
        "zlib_maximum_output_length": stream_bytes,
        "brotli_maximum_output_length": stream_bytes,
        "jbig2_maximum_output_length": stream_bytes,
        "image_maximum_buffer_size": stream_bytes,
        "stream_decoding_work_maximum_length": stream_bytes * 4,
        "stream_filters_maximum_length": 8,
        "page_tree_maximum_depth": 50,
        "page_tree_maximum_entries": max(max_pages * 4, 1000),
        "page_tree_maximum_page_entries": max(max_pages * 200, 50_000),
        "outline_maximum_entries": 10_000,
        "form_fields_maximum_entries": 10_000,
        "xform_maximum_invocations_per_extraction": 500,
        # Never shell out to an external decoder for an uploaded file.
        "jbig2dec_binary": None,
    }
    known = set(getattr(pypdf.Configuration, "__dataclass_fields__", {}))
    overwrite(**{k: v for k, v in wanted.items() if k in known})


def main(argv):
    path = argv[1]
    limits = json.loads(argv[2])
    max_pages = int(limits["max_pages"])
    max_chars = int(limits["max_chars"])
    min_chars = int(limits["min_text_chars"])
    max_seconds = float(limits["max_seconds"])
    stream_bytes = int(limits["max_stream_bytes"])
    deadline = time.monotonic() + max_seconds

    _apply_process_limits(limits.get("max_memory_mb"), max_seconds)

    import pypdf
    from pypdf import errors as pdf_errors

    limit_error = getattr(pdf_errors, "LimitReachedError", ())
    not_decrypted = getattr(pdf_errors, "FileNotDecryptedError", ())
    dependency_error = getattr(pdf_errors, "DependencyError", ())
    encrypted = False
    _configure_pypdf(stream_bytes, max_pages)

    pages = 0
    pages_read = 0
    try:
        reader = pypdf.PdfReader(path, strict=False)
        if reader.is_encrypted:
            encrypted = True
            # Many PDFs carry only an owner password and open with an empty
            # user password. Anything else needs a password we do not have.
            try:
                opened = reader.decrypt("")
            except Exception:
                opened = 0
            if not opened:
                return _emit(STATUS_ENCRYPTED, reason="password_required")

        pages = len(reader.pages)
        if pages > max_pages:
            return _emit(STATUS_LIMIT, pages=pages, limit="pages")

        parts = []
        total = 0
        body = 0
        truncated = False
        for index in range(pages):
            if time.monotonic() > deadline:
                return _emit(STATUS_LIMIT, pages=pages, pages_read=pages_read, limit="time")
            page_text = reader.pages[index].extract_text() or ""
            pages_read += 1
            page_text = page_text.strip()
            if not page_text:
                continue
            body += len(page_text)
            piece = "[Page %d]\n%s" % (index + 1, page_text)
            room = max_chars - total
            if len(piece) > room:
                parts.append(piece[:max(room, 0)])
                truncated = True
                break
            parts.append(piece)
            total += len(piece) + 2
        text = "\n\n".join(parts)
        # Lone surrogates cannot be encoded downstream; drop them here.
        text = text.encode("utf-8", "ignore").decode("utf-8", "ignore").replace("\x00", "")
        if body < min_chars:
            return _emit(STATUS_NO_TEXT, pages=pages, pages_read=pages_read,
                         reason="no_pages" if pages == 0 else "no_text_layer")
        return _emit(STATUS_TEXT, text=text, pages=pages, pages_read=pages_read, truncated=truncated,
                     limit="chars" if truncated else None)
    except not_decrypted:
        return _emit(STATUS_ENCRYPTED, pages=pages, reason="password_required")
    except limit_error:
        return _emit(STATUS_LIMIT, pages=pages, pages_read=pages_read, limit="parser")
    except (MemoryError, RecursionError):
        return _emit(STATUS_LIMIT, pages=pages, pages_read=pages_read, limit="memory")
    except dependency_error:
        # A cipher this install cannot handle: the file is still "encrypted"
        # from the user's point of view, not damaged.
        if encrypted:
            return _emit(STATUS_ENCRYPTED, pages=pages, reason="password_required")
        return _emit(STATUS_MALFORMED, pages=pages, pages_read=pages_read)
    except Exception:  # noqa: BLE001 - any parser failure is "malformed"
        return _emit(STATUS_MALFORMED, pages=pages, pages_read=pages_read)


if __name__ == "__main__":
    try:
        main(sys.argv)
    except (MemoryError, RecursionError):
        _emit(STATUS_LIMIT, limit="memory")
    except Exception:  # noqa: BLE001
        _emit(STATUS_MALFORMED)

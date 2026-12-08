"""Child-process PDF text extractor. Run as a script, never imported by the app.

    python -I pdf_text_worker.py <pdf path> <limits json>
    python -I pdf_text_worker.py --self-test [<limits json>]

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


class MemoryCeilingUnavailable(Exception):
    """The configured address-space ceiling could not be put in place."""


def _apply_process_limits(megabytes, seconds):
    """Address-space and CPU ceilings, set by this process on itself.

    Where the platform has rlimits, the memory ceiling is required: if it
    cannot be installed and no ceiling at least as low is already in force,
    MemoryCeilingUnavailable is raised and nothing is parsed. Platforms without
    the resource module (Windows) keep the documented fallback: the parent's
    wall-clock limit only."""
    try:
        import resource
    except ImportError:  # Windows: no rlimit; the parent's timeout still applies
        return
    if megabytes:
        if not hasattr(resource, "RLIMIT_AS"):   # no way to set the ceiling here
            raise MemoryCeilingUnavailable()
        limit = int(megabytes) * 1024 * 1024
        try:
            resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
        except (ValueError, OSError):
            try:
                soft, _hard = resource.getrlimit(resource.RLIMIT_AS)
            except (ValueError, OSError):
                soft = resource.RLIM_INFINITY
            if soft == resource.RLIM_INFINITY or soft > limit:
                raise MemoryCeilingUnavailable()
    cpu = int(seconds) + 2
    try:
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))
    except (ValueError, OSError):
        pass


class LimitsUnavailable(Exception):
    """The installed parser cannot take one of the limits this service sets."""

    def __init__(self, missing):
        super().__init__("parser limits unavailable")
        self.missing = list(missing)


def wanted_limits(stream_bytes, max_pages):
    return {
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


def _configure_pypdf(stream_bytes, max_pages):
    """Apply every limit, or refuse to parse at all.

    Fail closed: if the installed pypdf has no configuration API, or does not
    know one of the keys (renamed or removed in another version), nothing is
    parsed. A silently dropped limit is worse than no service.
    """
    import pypdf

    wanted = wanted_limits(stream_bytes, max_pages)
    overwrite = getattr(pypdf, "overwrite_configuration", None)
    reader = getattr(pypdf, "get_configuration", None)
    known = set(getattr(getattr(pypdf, "Configuration", None), "__dataclass_fields__", {}))
    if overwrite is None or reader is None:
        raise LimitsUnavailable(sorted(wanted))
    missing = sorted(k for k in wanted if k not in known)
    if missing:
        raise LimitsUnavailable(missing)
    overwrite(**wanted)
    active = reader()
    wrong = sorted(k for k, v in wanted.items() if getattr(active, k, object()) != v)
    if wrong:
        raise LimitsUnavailable(wrong)
    return wanted


def self_test(spec=None):
    """Prove this process can import the parser, apply every limit and read a
    document, without any upload and under the same process limits a real
    parse runs with. Prints one JSON object."""
    import io

    spec = spec or {}
    try:
        _apply_process_limits(int(spec.get("max_memory_mb") or 0), float(spec.get("max_seconds") or 30))
    except MemoryCeilingUnavailable:
        return _raw_emit({"status": "service_fault", "missing": ["max_memory_mb"]})

    import pypdf

    try:
        applied = _configure_pypdf(int(spec.get("max_stream_bytes") or 25 * 1024 * 1024),
                                   int(spec.get("max_pages") or 500))
    except LimitsUnavailable as exc:
        return _raw_emit({"status": "service_fault", "missing": exc.missing})
    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=72, height=72)
    buffer = io.BytesIO()
    writer.write(buffer)
    buffer.seek(0)
    pages = len(pypdf.PdfReader(buffer, strict=False).pages)
    _raw_emit({
        "status": "self_test_ok" if pages == 1 else "self_test_failed",
        "pypdf": getattr(pypdf, "__version__", "unknown"),
        "applied": {k: applied[k] for k in sorted(applied)},
        "missing": [],
    })


def _raw_emit(obj):
    sys.stdout.buffer.write(json.dumps(obj, ensure_ascii=True).encode("ascii"))
    sys.stdout.buffer.flush()


def main(argv):
    path = argv[1]
    limits = json.loads(argv[2])
    max_pages = int(limits["max_pages"])
    max_chars = int(limits["max_chars"])
    min_chars = int(limits["min_text_chars"])
    max_seconds = float(limits["max_seconds"])
    stream_bytes = int(limits["max_stream_bytes"])
    deadline = time.monotonic() + max_seconds

    try:
        _apply_process_limits(limits.get("max_memory_mb"), max_seconds)
    except MemoryCeilingUnavailable:
        # Refuse before the parser is even imported: no ceiling, no parse.
        return _raw_emit({"status": "service_fault", "missing": ["max_memory_mb"]})

    import pypdf
    from pypdf import errors as pdf_errors

    limit_error = getattr(pdf_errors, "LimitReachedError", ())
    not_decrypted = getattr(pdf_errors, "FileNotDecryptedError", ())
    dependency_error = getattr(pdf_errors, "DependencyError", ())
    encrypted = False
    try:
        _configure_pypdf(stream_bytes, max_pages)
    except LimitsUnavailable as exc:
        return _raw_emit({"status": "service_fault", "missing": exc.missing})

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
    if len(sys.argv) in (2, 3) and sys.argv[1] == "--self-test":
        try:
            self_test(json.loads(sys.argv[2]) if len(sys.argv) == 3 else None)
        except BaseException:  # noqa: BLE001 - any failure is "not usable"
            _raw_emit({"status": "self_test_failed", "missing": None})
        sys.exit(0)
    try:
        main(sys.argv)
    except ImportError:
        # The parser is not importable here: a fault of this service.
        _raw_emit({"status": "service_fault", "missing": None})
    except (MemoryError, RecursionError):
        _emit(STATUS_LIMIT, limit="memory")
    except Exception:  # noqa: BLE001
        _emit(STATUS_MALFORMED)

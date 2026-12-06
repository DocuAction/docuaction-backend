"""Log redaction applies in BOTH log formats (FS-23, 2026-12-05).

Before this change `DOCUACTION_LOG_FORMAT=plain` installed a bare
`logging.Formatter`, so a credential-shaped value in a log message, an
exception message or a traceback was written verbatim. These tests drive the
real `configure_logging()` under each format, capture what the root handler
writes, and assert that the secret-shaped value never appears.

The "secrets" are synthetic and assembled at run time so that no
credential-shaped literal is committed.
"""

from __future__ import annotations

import io
import json
import logging

import pytest

from app.core import logging_config
from app.core.logging_config import (JsonFormatter, RedactingFormatter,
                                     configure_logging, redacting_stream_handler)

SYNTHETIC = "synthetic" + "-not-a-real-value-" + "0123456789abcdef"


@pytest.fixture
def root_capture(monkeypatch):
    """Run configure_logging() and redirect its handler into a buffer; restore after."""
    root = logging.getLogger()
    saved_handlers, saved_level = list(root.handlers), root.level

    def _install(fmt: str) -> io.StringIO:
        monkeypatch.setenv("DOCUACTION_LOG_FORMAT", fmt)
        used = configure_logging("INFO")
        assert used == fmt
        buf = io.StringIO()
        (handler,) = root.handlers
        handler.setStream(buf)
        return buf

    yield _install
    for h in list(root.handlers):
        root.removeHandler(h)
    for h in saved_handlers:
        root.addHandler(h)
    root.setLevel(saved_level)


CASES = [
    ("kv password", "connecting with password=%s now"),
    ("kv api_key", "SAM call failed: https://api.example.invalid/x?api_key=%s&q=1"),
    ("bearer", "upstream said Authorization: Bearer %s"),
    ("url credential", "dsn postgresql://someuser:%s@db.example.invalid:5432/app"),
    ("client_secret json", '{"client_secret": "%s"}'),
]


@pytest.mark.parametrize("fmt", ["plain", "json"])
@pytest.mark.parametrize("label,template", CASES, ids=[c[0] for c in CASES])
def test_message_is_redacted_in_every_format(root_capture, fmt, label, template):
    buf = root_capture(fmt)
    logging.getLogger("docuaction.test").info(template, SYNTHETIC)
    out = buf.getvalue()
    assert out.strip(), "nothing was logged"
    assert SYNTHETIC not in out, f"{label}: secret-shaped value leaked in {fmt} format"
    assert "[REDACTED]" in out


@pytest.mark.parametrize("fmt", ["plain", "json"])
def test_exception_text_and_traceback_are_redacted(root_capture, fmt):
    buf = root_capture(fmt)
    try:
        raise RuntimeError(f"driver echoed token={SYNTHETIC}")
    except RuntimeError:
        logging.getLogger("docuaction.test").exception("call failed")
    out = buf.getvalue()
    assert "Traceback" in out or '"stack"' in out
    assert SYNTHETIC not in out


def test_plain_format_keeps_its_human_readable_shape(root_capture):
    buf = root_capture("plain")
    logging.getLogger("docuaction.shape").warning("hello %s", "world")
    line = buf.getvalue().strip()
    assert "WARNING:docuaction.shape:hello world" in line
    with pytest.raises(json.JSONDecodeError):
        json.loads(line)


def test_plain_handler_uses_the_redacting_formatter(root_capture):
    root_capture("plain")
    (handler,) = logging.getLogger().handlers
    assert isinstance(handler.formatter, RedactingFormatter)


def test_unknown_format_falls_back_to_json(monkeypatch, root_capture):
    root_capture("json")
    monkeypatch.setenv("DOCUACTION_LOG_FORMAT", "something-else")
    assert configure_logging("INFO") == "json"
    (handler,) = logging.getLogger().handlers
    assert isinstance(handler.formatter, JsonFormatter)


def test_cli_seed_handler_redacts():
    handler = redacting_stream_handler("%(levelname)s %(name)s: %(message)s")
    buf = io.StringIO()
    handler.setStream(buf)
    log = logging.getLogger("docuaction.seed.test")
    log.addHandler(handler)
    log.propagate = False
    try:
        log.warning("seed using secret=%s", SYNTHETIC)
    finally:
        log.removeHandler(handler)
        log.propagate = True
    out = buf.getvalue()
    assert out.startswith("WARNING docuaction.seed.test: ")
    assert SYNTHETIC not in out


def test_no_seed_script_installs_an_unredacted_basicconfig():
    """Guard: the two seed entry points use the redacting handler, not a bare format."""
    import inspect

    from app.platform_config import seed as platform_seed
    from app.tefca_registry import seed as registry_seed

    for mod in (platform_seed, registry_seed):
        src = inspect.getsource(mod.main)
        assert "redacting_stream_handler" in src, mod.__name__
        assert "format=" not in src, mod.__name__


def test_module_docstring_no_longer_advertises_an_opt_out():
    assert "Opt out" not in (logging_config.__doc__ or "")

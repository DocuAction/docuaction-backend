"""The PDF worker refuses to parse when its memory ceiling cannot be installed.

Review finding (PR #285, CodeRabbit): `_apply_process_limits` swallowed a
failed `setrlimit(RLIMIT_AS, ...)`, so on Linux the worker could go on to load
the parser with no address-space bound at all, and the self-test suppressed the
same error, so the image gate could still pass.

The ordering (limits before `import pypdf`) was already correct and is pinned in
tests/test_pdf_local_extraction_2026_12_06.py. This file pins the failure path:

* setrlimit fails and no ceiling at least as low is in force -> service_fault,
  before the parser is imported, for both a parse and the self-test;
* setrlimit fails but a lower ceiling is already in force -> the parse goes on;
* no `resource` module (Windows) -> unchanged documented fallback.

No subprocess and no real rlimit change: `resource` and `pypdf` are replaced in
sys.modules for the duration of each test.
"""
from __future__ import annotations

import json
import sys
import types

import pytest

from app.services import pdf_text_worker as worker

pytestmark = pytest.mark.regression

MB = 1024 * 1024
INFINITY = -1


def _fake_resource(*, set_fails: bool, current_soft: int):
    calls = []
    fake = types.SimpleNamespace(RLIMIT_AS=9, RLIMIT_CPU=0, RLIM_INFINITY=INFINITY, calls=calls)

    def setrlimit(which, limits):
        calls.append((which, limits))
        if which == fake.RLIMIT_AS and set_fails:
            raise OSError("synthetic: cannot set RLIMIT_AS")

    def getrlimit(which):
        return (current_soft, current_soft)

    fake.setrlimit = setrlimit
    fake.getrlimit = getrlimit
    return fake


@pytest.fixture
def no_parser(monkeypatch):
    """Any attempt to import pypdf fails loudly: proves the parser was never loaded."""
    monkeypatch.setitem(sys.modules, "pypdf", None)
    monkeypatch.setitem(sys.modules, "pypdf.errors", None)


def _limits(memory_mb=1024):
    return json.dumps({"max_pages": 10, "max_chars": 1000, "min_text_chars": 1,
                       "max_seconds": 5, "max_stream_bytes": MB, "max_memory_mb": memory_mb})


def _out(capsysbinary):
    return json.loads(capsysbinary.readouterr().out.decode("ascii"))


def test_failed_ceiling_with_no_existing_bound_is_refused(monkeypatch):
    monkeypatch.setitem(sys.modules, "resource", _fake_resource(set_fails=True, current_soft=INFINITY))
    with pytest.raises(worker.MemoryCeilingUnavailable):
        worker._apply_process_limits(1024, 5)


def test_failed_ceiling_with_a_higher_existing_bound_is_refused(monkeypatch):
    monkeypatch.setitem(sys.modules, "resource", _fake_resource(set_fails=True, current_soft=2048 * MB))
    with pytest.raises(worker.MemoryCeilingUnavailable):
        worker._apply_process_limits(1024, 5)


def test_failed_ceiling_with_a_lower_existing_bound_is_accepted(monkeypatch):
    monkeypatch.setitem(sys.modules, "resource", _fake_resource(set_fails=True, current_soft=512 * MB))
    worker._apply_process_limits(1024, 5)  # a stricter ceiling is already in force


def test_installed_ceiling_is_accepted(monkeypatch):
    fake = _fake_resource(set_fails=False, current_soft=INFINITY)
    monkeypatch.setitem(sys.modules, "resource", fake)
    worker._apply_process_limits(1024, 5)
    assert (fake.RLIMIT_AS, (1024 * MB, 1024 * MB)) in fake.calls


def test_no_resource_module_keeps_the_documented_fallback(monkeypatch):
    monkeypatch.setitem(sys.modules, "resource", None)  # import resource -> ImportError
    worker._apply_process_limits(1024, 5)


def test_parse_emits_service_fault_before_loading_the_parser(monkeypatch, capsysbinary, no_parser):
    monkeypatch.setitem(sys.modules, "resource", _fake_resource(set_fails=True, current_soft=INFINITY))
    worker.main(["pdf_text_worker.py", "synthetic-unused.pdf", _limits()])
    out = _out(capsysbinary)
    assert out == {"status": "service_fault", "missing": ["max_memory_mb"]}


def test_self_test_emits_service_fault_before_loading_the_parser(monkeypatch, capsysbinary, no_parser):
    monkeypatch.setitem(sys.modules, "resource", _fake_resource(set_fails=True, current_soft=INFINITY))
    worker.self_test({"max_memory_mb": 1024, "max_seconds": 5})
    out = _out(capsysbinary)
    assert out == {"status": "service_fault", "missing": ["max_memory_mb"]}


def test_a_build_without_rlimit_as_emits_service_fault(monkeypatch, capsysbinary, no_parser):
    fake = _fake_resource(set_fails=False, current_soft=INFINITY)
    del fake.RLIMIT_AS
    monkeypatch.setitem(sys.modules, "resource", fake)
    worker.main(["pdf_text_worker.py", "synthetic-unused.pdf", _limits()])
    assert _out(capsysbinary) == {"status": "service_fault", "missing": ["max_memory_mb"]}

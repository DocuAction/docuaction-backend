"""Collects app/bulletin_intelligence/test_bulletin_enhancements.py.

That file holds 17 unit tests for the Bulletin scoring, clustering, boolean
filter, story repository, health monitor and editorial rules. It sits under
`app/`, and both pytest.ini (`testpaths = tests`) and CI (`pytest tests/`) look
only under `tests/`, so no job has been running it.

This wrapper runs those same tests from `tests/` without moving or editing the
file. The file imports its subjects as top-level modules (`import scoring`) by
putting its own directory at the front of sys.path. That is contained here: the
directory is on sys.path only while this module's tests run, and the top-level
module names it introduces are removed from sys.modules afterwards, so no other
test can pick up `scoring` or `engine` by its bare name.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

SOURCE = (Path(__file__).resolve().parent.parent
          / "app" / "bulletin_intelligence" / "test_bulletin_enhancements.py")
_DIR = str(SOURCE.parent)
EXPECTED_TESTS = 17


def _drop_path() -> None:
    while _DIR in sys.path:
        sys.path.remove(_DIR)


def _top_level_modules_from_dir() -> list:
    found = []
    for name, module in list(sys.modules.items()):
        origin = getattr(module, "__file__", None) or ""
        if "." not in name and origin and str(Path(origin).parent) == _DIR:
            found.append(name)
    return found


def _load():
    before = set(sys.modules)
    spec = importlib.util.spec_from_file_location("_bulletin_enhancements_source", SOURCE)
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)      # inserts _DIR into sys.path itself
    finally:
        _drop_path()
        for name in _top_level_modules_from_dir():
            if name not in before:
                sys.modules.pop(name, None)
    return module


_source = _load()
_tests = {name: obj for name, obj in vars(_source).items()
          if name.startswith("test_") and callable(obj)}
globals().update(_tests)


@pytest.fixture(autouse=True, scope="module")
def _bulletin_dir_importable():
    """Several of the tests import their subject inside the test body."""
    before = set(sys.modules)
    sys.path.insert(0, _DIR)
    try:
        yield
    finally:
        _drop_path()
        for name in _top_level_modules_from_dir():
            if name not in before:
                sys.modules.pop(name, None)


def test_the_wrapper_collected_every_test_in_the_source_file():
    """Fails if a test is added to or removed from the source file unnoticed."""
    import ast

    declared = [n.name for n in ast.parse(SOURCE.read_text(encoding="utf-8")).body
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                and n.name.startswith("test_")]
    assert sorted(declared) == sorted(_tests)
    assert len(_tests) == EXPECTED_TESTS

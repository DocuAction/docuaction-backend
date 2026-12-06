"""Image build check for the PDF text reader, and two reader limits.

1. The Dockerfile runs the reader's self-test after the application is copied
   in, on one line, and the build fails unless the self-test passes.
2. document_processor checks a DOCX/XLSX archive's expanded size before it
   opens it, and reads a bounded number of rows per sheet.
3. A PDF read waits a few seconds for a free reader slot, not the whole parse
   time limit.

No database, no network. Synthetic files only.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from app.core.config import settings
from app.services import document_processor, pdf_text
from app.services.pdf_text import PdfStatus, extract_pdf_text

ROOT = Path(__file__).resolve().parent.parent
WORKER_RELATIVE = "app/services/pdf_text_worker.py"


# ── 1. Dockerfile: the reader's self-test is part of the build ──────────────

def _dockerfile_lines() -> list[str]:
    return (ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines()


def _self_test_instructions() -> list[tuple[int, str]]:
    return [(i, line) for i, line in enumerate(_dockerfile_lines())
            if not line.lstrip().startswith("#") and "pdf_text_worker.py" in line]


def _self_test_command() -> str:
    found = _self_test_instructions()
    assert len(found) == 1, "the Dockerfile must run the PDF reader self-test exactly once"
    line = found[0][1]
    assert line.startswith("RUN "), line
    return line[len("RUN "):]


def test_dockerfile_runs_the_reader_self_test_after_the_copy_on_one_line():
    lines = _dockerfile_lines()
    found = _self_test_instructions()
    assert len(found) == 1, "the Dockerfile must run the PDF reader self-test exactly once"
    index, line = found[0]
    # After the application files are in the image, and before the last stage
    # settings: the script it runs is the one the image ships.
    assert lines.index("COPY . .") < index
    # As the user the application runs as, so it also proves that user can
    # read the script and import the parser.
    assert lines.index("USER appuser") < index
    # Under the address-space ceiling a real parse gets by default.
    source = (ROOT / "app" / "core" / "config.py").read_text(encoding="utf-8")
    default_mb = int(re.search(r"PDF_MAX_MEMORY_MB: int = (\d+)", source).group(1))
    spec = json.loads(re.search(r"--self-test '([^']+)'", line).group(1))
    assert spec == {"max_memory_mb": default_mb}
    # One line: the registry's build service reads the Dockerfile before
    # building and does not accept a continued `RUN`.
    assert line.startswith("RUN ") and not line.rstrip().endswith("\\")
    assert not lines[index - 1].rstrip().endswith("\\")
    # The same invocation the application uses (isolated mode, same script).
    assert f"python -I {WORKER_RELATIVE} --self-test" in line
    # The script answers on stdout and always exits 0, so the answer is checked.
    assert "self_test_ok" in line and "exit 1" in line
    # Nothing that would let a failed check through.
    assert "|| true" not in line and "|| :" not in line


def _stub_worker(directory: Path, body: str) -> Path:
    target = directory / WORKER_RELATIVE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")
    return directory


def _run_build_step(cwd: Path) -> subprocess.CompletedProcess:
    shell = shutil.which("sh")
    if shell is None or shutil.which("python") is None:
        pytest.skip("needs `sh` and `python` on PATH to run the Dockerfile command")
    return subprocess.run([shell, "-c", _self_test_command()], cwd=str(cwd), capture_output=True,
                          timeout=180, check=False)


@pytest.mark.parametrize("name, body", [
    ("limits_missing", "import sys; sys.stdout.write('{\"status\": \"service_fault\", \"missing\": [\"a_limit\"]}')"),
    ("self_test_failed", "import sys; sys.stdout.write('{\"status\": \"self_test_failed\", \"missing\": null}')"),
    ("no_answer", "pass"),
    ("crash", "raise SystemExit(3)"),
    ("parser_not_importable", "import a_module_that_is_not_installed_here"),
    ("ok_only_in_a_message", "import sys; sys.stdout.write('{\"status\": \"service_fault\", \"note\": \"self_test_ok\"}')"),
])
def test_build_step_fails_when_the_reader_does_not_pass(tmp_path, name, body):
    done = _run_build_step(_stub_worker(tmp_path, body))
    assert done.returncode != 0, done.stdout
    assert b"FAIL" in done.stdout


def test_build_step_passes_when_the_reader_answers_ok(tmp_path):
    body = "import sys; sys.stdout.write('{\"status\": \"self_test_ok\", \"pypdf\": \"x\", \"applied\": {}, \"missing\": []}')"
    done = _run_build_step(_stub_worker(tmp_path, body))
    assert done.returncode == 0, done.stdout
    assert b"self_test_ok" in done.stdout and b"FAIL" not in done.stdout


def test_build_step_agrees_with_the_real_reader_on_this_installation():
    """The real script, with the parser installed here. Where the parser takes
    every limit the step passes; where it does not, the step fails. Either
    way the step's exit status is the self-test's answer."""
    direct = subprocess.run([sys.executable, "-I", str(ROOT / WORKER_RELATIVE), "--self-test"],
                            capture_output=True, timeout=120, check=False)
    try:
        status = json.loads(direct.stdout.decode("ascii")).get("status")
    except ValueError:
        status = None
    if Path(sys.executable).resolve() != Path(shutil.which("python") or "").resolve():
        pytest.skip("`python` on PATH is not the interpreter running the tests")
    done = _run_build_step(ROOT)
    assert (done.returncode == 0) is (status == "self_test_ok"), (status, done.stdout)


def test_build_step_passes_on_the_pinned_parser():
    import pypdf

    pinned = None
    for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        match = re.match(r"pypdf==([0-9.]+)", line.strip())
        if match:
            pinned = match.group(1)
    assert pinned, "pypdf is not pinned in requirements.txt"
    if pypdf.__version__ != pinned:
        pytest.skip(f"installed pypdf {pypdf.__version__} is not the pinned {pinned}")
    if Path(sys.executable).resolve() != Path(shutil.which("python") or "").resolve():
        pytest.skip("`python` on PATH is not the interpreter running the tests")
    done = _run_build_step(ROOT)
    assert done.returncode == 0, done.stdout


# ── 2. document_processor: Office archives ──────────────────────────────────

def _zip_with(path: Path, entries) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return path


def _forbid(message):
    def _raise(*args, **kwargs):
        raise AssertionError(message)
    return _raise


def test_processor_refuses_an_over_expanding_docx_before_opening_it(tmp_path, monkeypatch):
    docx = pytest.importorskip("docx")
    monkeypatch.setattr(settings, "DOCUMENT_MAX_UPLOAD_BYTES", 1000, raising=False)
    monkeypatch.setattr(docx, "Document", _forbid("the archive was opened"))
    path = _zip_with(tmp_path / "big.docx", [("word/document.xml", b"x" * 5000)])
    assert path.stat().st_size < 1000                     # small on disk, large expanded
    result = document_processor.extract_text(str(path))
    assert (result["method"], result["status"], result["text"], result["word_count"]) == (
        "failed", "limit_exceeded", "", 0)
    assert result["error"] == pdf_text.FILE_LIMIT_MESSAGE
    assert "AssertionError" not in result["error"] and str(tmp_path) not in result["error"]


def test_processor_refuses_an_over_expanding_xlsx_before_opening_it(tmp_path, monkeypatch):
    openpyxl = pytest.importorskip("openpyxl")
    monkeypatch.setattr(settings, "DOCUMENT_MAX_UPLOAD_BYTES", 1000, raising=False)
    monkeypatch.setattr(openpyxl, "load_workbook", _forbid("the archive was opened"))
    path = _zip_with(tmp_path / "big.xlsx", [("xl/worksheets/sheet1.xml", b"x" * 5000)])
    assert path.stat().st_size < 1000
    result = document_processor.extract_text(str(path))
    assert (result["method"], result["status"], result["text"], result["word_count"]) == (
        "failed", "limit_exceeded", "", 0)
    assert result["error"] == pdf_text.FILE_LIMIT_MESSAGE


def test_processor_still_reads_a_docx_within_the_limit(tmp_path):
    docx = pytest.importorskip("docx")
    document = docx.Document()
    document.add_paragraph("A synthetic paragraph for the reader.")
    table = document.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text, table.rows[0].cells[1].text = "left", "right"
    path = tmp_path / "ok.docx"
    document.save(str(path))
    result = document_processor.extract_text(str(path))
    assert result["method"] == "docx_extraction" and "status" not in result
    assert "synthetic paragraph" in result["text"] and "left | right" in result["text"]


def test_processor_still_reads_an_xlsx_within_the_limit(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Data"
    sheet.append(["name", "value"])
    sheet.append(["alpha", 1])
    path = tmp_path / "ok.xlsx"
    workbook.save(str(path))
    result = document_processor.extract_text(str(path))
    assert result["method"] == "excel_extraction" and result["pages"] == 1
    assert "--- Sheet: Data ---" in result["text"] and "alpha | 1" in result["text"]
    assert result.get("truncated") is False


def test_processor_reads_a_bounded_number_of_rows_per_sheet(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    cap = document_processor.EXCEL_MAX_ROWS_PER_SHEET
    assert cap == 500                                     # the same bound the upload route applies
    workbook = openpyxl.Workbook()
    first = workbook.active
    first.title = "Long"
    for i in range(cap + 40):
        first.append([f"row{i:04d}", i])
    second = workbook.create_sheet("Short")
    second.append(["only", "row"])
    path = tmp_path / "long.xlsx"
    workbook.save(str(path))
    result = document_processor.extract_text(str(path))
    text = result["text"]
    assert result["method"] == "excel_extraction" and result["truncated"] is True
    assert f"row{cap - 1:04d}" in text and f"row{cap:04d}" not in text
    assert "... (truncated)" in text
    # A long sheet does not stop the sheets after it from being read.
    assert "--- Sheet: Short ---" in text and "only | row" in text


# ── 3. pdf_text: the wait for a reader slot ─────────────────────────────────

class _FullSlots:
    """Stands in for the semaphore: never free, records how long it was asked to wait."""

    def __init__(self):
        self.timeouts = []
        self.released = 0

    def acquire(self, timeout=None):
        self.timeouts.append(timeout)
        return False

    def release(self):
        self.released += 1


def _pdf(path: Path) -> Path:
    from reportlab.pdfgen import canvas

    sheet = canvas.Canvas(str(path))
    sheet.drawString(72, 720, "synthetic text for the reader, long enough to count")
    sheet.save()
    return path


def test_slot_wait_is_a_few_seconds_not_the_parse_time_limit(tmp_path, monkeypatch):
    slots = _FullSlots()
    monkeypatch.setattr(pdf_text, "_worker_slots", lambda: slots)
    monkeypatch.setattr(pdf_text, "worker_ready", lambda: True)
    monkeypatch.setattr(pdf_text.subprocess, "Popen", _forbid("a parser was started without a slot"))
    limits = pdf_text.current_limits()
    assert limits.max_seconds == 20.0
    result = extract_pdf_text(_pdf(tmp_path / "t.pdf"), limits, user_key="u1")
    assert (result.status, result.text) == (PdfStatus.READER_BUSY, "")
    assert len(slots.timeouts) == 1 and slots.released == 0
    waited = slots.timeouts[0]
    assert waited is not None and 0 < waited <= 5.0
    assert waited == pdf_text.PDF_SLOT_WAIT_SECONDS
    # Not longer than the client is told to wait before trying again.
    assert waited <= pdf_text.RETRY_AFTER[PdfStatus.READER_BUSY]
    # The per-user count is given back, so the user's next request is not refused.
    assert pdf_text._user_inflight.get("u1") is None


def test_slot_wait_never_exceeds_a_shorter_parse_time_limit(tmp_path, monkeypatch):
    import dataclasses

    slots = _FullSlots()
    monkeypatch.setattr(pdf_text, "_worker_slots", lambda: slots)
    monkeypatch.setattr(pdf_text, "worker_ready", lambda: True)
    limits = dataclasses.replace(pdf_text.current_limits(), max_seconds=0.2)
    result = extract_pdf_text(_pdf(tmp_path / "t.pdf"), limits)
    assert result.status is PdfStatus.READER_BUSY and slots.timeouts == [0.2]

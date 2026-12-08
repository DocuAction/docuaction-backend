"""Document handling: findings from the review of backend PR #285."""
import asyncio
import types

import pytest

from app.services import ai_engine, document_processor, enterprise_worker, pdf_text
from app.services.pii_masking import mask_pii


@pytest.mark.parametrize("address", ["12-3456789@example.org", "123-45-6789@example.org",
                                     "5551234567@example.org"])
def test_an_address_with_a_number_before_the_at_sign_is_masked_whole(address):
    masked, count = mask_pii(f"Write to {address} today.")
    assert masked == "Write to [EMAIL_REDACTED] today." and count == 1


@pytest.mark.parametrize("value", [
    "4111 1111 1111 1111@example.org", "555 123 4567@example.org",
    "account 123456789012@example.org", "EIN: 12-3456789@example.org",
])
def test_a_number_that_runs_into_an_address_is_masked_with_it(value):
    masked, count = mask_pii(f"Ref: {value} today.")
    assert masked == "Ref: [EMAIL_REDACTED] today." and count == 1


def test_a_reader_thread_that_cannot_start_does_not_leave_the_child(monkeypatch, tmp_path):
    events = []

    class Child:
        stdout = types.SimpleNamespace(close=lambda: events.append("close"))

        def kill(self):
            events.append("kill")

        def wait(self, timeout=None):
            events.append("wait")

    class NoThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(pdf_text.subprocess, "Popen", lambda *a, **k: Child())
    monkeypatch.setattr(pdf_text, "_worker_slots",
                        lambda: types.SimpleNamespace(acquire=lambda timeout=None: True,
                                                      release=lambda: events.append("release")))
    monkeypatch.setattr(pdf_text.threading, "Thread", NoThread)
    result = pdf_text._run_worker(str(tmp_path / "a.pdf"), pdf_text.current_limits())
    assert result.status == pdf_text.PdfStatus.SERVICE_UNAVAILABLE
    assert events == ["kill", "wait", "close", "release"]


def test_a_job_with_no_readable_text_is_failed_not_completed(monkeypatch):
    job = types.SimpleNamespace(status="pending", context_id=None, input_params={}, job_type="summary",
                                created_by="u", retry_count=0)
    states = []

    class Db:
        async def execute(self, *args, **kwargs):
            return types.SimpleNamespace(scalar_one_or_none=lambda: job)

    async def transition(db, kind, job_id, state, *args, **kwargs):
        states.append(state)

    async def nothing_read(**kwargs):
        return {"decisions": [], "tasks": [], "_meta": {"status": "no_text", "model_used": "none"}}

    monkeypatch.setattr(enterprise_worker, "transition_state", transition)
    monkeypatch.setattr(ai_engine, "process_document", nothing_read)
    outcome = asyncio.run(enterprise_worker.process_job(Db(), "j", "t"))
    assert outcome["success"] is False and outcome["retry_count"] == 1
    assert states == ["processing", "failed"]


def test_blank_rows_are_skipped_but_the_walk_is_bounded(monkeypatch):
    walked = []

    def rows(values_only=True):
        yield ("first", None)
        for n in range(1_000_000):
            walked.append(n)
            yield (None, None)
        yield ("far below", None)

    class Book:
        sheetnames = ["s"]

        def __getitem__(self, name):
            return types.SimpleNamespace(iter_rows=rows)

        def close(self):
            pass

    import openpyxl

    monkeypatch.setattr(document_processor, "check_office_archive", lambda path: None)
    monkeypatch.setattr(openpyxl, "load_workbook", lambda *a, **k: Book())
    result = document_processor._extract_excel("unused.xlsx")
    assert result["truncated"] is True and "far below" not in result["text"]
    assert result["text"].splitlines() == ["--- Sheet: s ---", "first | ", "... (truncated)"]
    assert len(walked) <= document_processor.EXCEL_MAX_ROWS_SCANNED_PER_SHEET


def _workbook(tmp_path, cells):
    from openpyxl import Workbook

    wb = Workbook()
    for row, column, value in cells:
        wb.active.cell(row=row, column=column, value=value)
    path = tmp_path / "wide.xlsx"
    wb.save(path)
    return str(path)


def test_a_stray_cell_in_the_last_column_is_kept_without_padding_the_sheet(tmp_path):
    cells = [(i, 1, f"row {i}") for i in range(1, 21)] + [(1, 16384, "far")]
    out = document_processor._extract_excel(_workbook(tmp_path, cells))
    assert out["truncated"] is False
    assert "row 20" in out["text"] and "A=row 1 | XFD=far" in out["text"]
    assert len(out["text"]) < 1000


def test_content_far_to_the_right_is_not_lost(tmp_path):
    out = document_processor._extract_excel(_workbook(tmp_path, [(1, 513, "only value")]))
    assert out["truncated"] is False and "only value" in out["text"]


def test_a_sheet_that_is_wide_on_every_row_stops_at_the_cell_limit(tmp_path):
    cells = [(i, 16384, "x") for i in range(1, 201)]
    out = document_processor._extract_excel(_workbook(tmp_path, cells))
    assert out["truncated"] is True and len(out["text"]) < 2000


def test_the_cell_limit_covers_the_whole_workbook(tmp_path, monkeypatch):
    from openpyxl import Workbook

    monkeypatch.setattr(document_processor, "EXCEL_MAX_CELLS_SCANNED", 3)
    wb = Workbook()
    wb.active.title = "one"
    for sheet in (wb.active, wb.create_sheet("two")):
        for row in range(1, 6):
            sheet.cell(row=row, column=1, value=f"{sheet.title} {row}")
    path = tmp_path / "many.xlsx"
    wb.save(path)

    out = document_processor._extract_excel(str(path))
    assert out["truncated"] is True and "one 3" in out["text"]
    assert "one 4" not in out["text"] and "two" not in out["text"]


def test_a_sheet_ending_exactly_at_the_limit_stops_the_workbook(tmp_path, monkeypatch):
    from openpyxl import Workbook

    monkeypatch.setattr(document_processor, "EXCEL_MAX_CELLS_SCANNED", 2)
    wb = Workbook()
    wb.active.title = "one"
    wb.active.append(["a"])
    wb.active.append(["b"])
    wb.create_sheet("two").append(["c"])
    path = tmp_path / "exact.xlsx"
    wb.save(path)

    out = document_processor._extract_excel(str(path))
    assert out["truncated"] is True and "two" not in out["text"]


def test_wide_rows_holding_only_spaces_are_blank(tmp_path):
    cells = [(i, 600, "   ") for i in range(1, 11)] + [(11, 1, "real")]
    out = document_processor._extract_excel(_workbook(tmp_path, cells))
    assert out["text"].splitlines()[1:] == ["real"]


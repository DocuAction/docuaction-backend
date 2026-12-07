"""Document handling: findings from the review of backend PR #285."""
import asyncio
import types

import pytest

from app.services import ai_engine, enterprise_worker, pdf_text
from app.services.pii_masking import mask_pii


@pytest.mark.parametrize("address", ["12-3456789@example.org", "123-45-6789@example.org",
                                     "5551234567@example.org"])
def test_an_address_with_a_number_before_the_at_sign_is_masked_whole(address):
    masked, count = mask_pii(f"Write to {address} today.")
    assert masked == "Write to [EMAIL_REDACTED] today." and count == 1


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

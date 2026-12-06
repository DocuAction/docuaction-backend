"""POST /api/intelligence/auto-process/{document_id} gives the engine text.

The engine's entry point takes the document's text. The route must read the
text from the caller's own document and pass that, must not save the engine's
error result as an output, and must not report such a run as complete.

The route function is called directly with an in-memory session; the text
reader and the engine are replaced, so no file, database, or model is used.
"""

from __future__ import annotations

import json
import types
import uuid

import pytest
from fastapi import HTTPException

from app.api import intelligence_routes as intel
from app.models.database import Document, Output
from app.services import ai_engine, document_extractor, plan_enforcement
from app.services.pdf_text import DocumentExtractionError, PdfStatus

pytestmark = pytest.mark.regression

TEXT = "SYNTHETIC-AUTO-PROCESS-TEXT " * 40
ALL_TYPES = ["summary", "actions", "insights", "email", "brief"]


class _Result:
    def __init__(self, one=None, many=()):
        self._one, self._many = one, list(many)

    def scalar_one_or_none(self):
        return self._one

    def scalars(self):
        return self

    def all(self):
        return self._many

    def scalar(self):
        return 0


class _Session:
    """First query: the document. Second query: the outputs that exist."""

    def __init__(self, doc, existing=()):
        self.doc, self.existing = doc, list(existing)
        self.added, self.queries, self.commits = [], 0, 0

    async def execute(self, *_args, **_kwargs):
        self.queries += 1
        if self.queries == 1:
            return _Result(one=self.doc)
        return _Result(many=self.existing)

    def add(self, obj):
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        self.added.append(obj)

    async def flush(self):
        pass

    async def commit(self):
        self.commits += 1

    @property
    def outputs(self):
        return [o for o in self.added if isinstance(o, Output)]


def _user():
    return types.SimpleNamespace(id=uuid.uuid4(), plan="free", role="contributor",
                                 email="auto-process@synthetic-test.docuaction.invalid")


def _doc(user):
    return Document(id=uuid.uuid4(), user_id=user.id, filename="synthetic.txt",
                    file_path="synthetic/not-on-disk.txt", file_type="txt", status="uploaded")


@pytest.fixture
def wired(monkeypatch):
    """Replace the reader, the plan check and the engine; record every call."""
    seen = types.SimpleNamespace(engine=[], reader=[], plan=[], text=TEXT, results={}, reader_error=None)

    async def _extract_text(file_path, file_type=None, **kwargs):
        seen.reader.append((file_path, file_type, kwargs))
        if seen.reader_error is not None:
            raise seen.reader_error
        return seen.text

    async def _limit(db, user_id, plan):
        seen.plan.append((user_id, plan))

    async def _engine(*args, **kwargs):
        seen.engine.append((args, kwargs))
        action = kwargs.get("action_type")
        if action in seen.results:
            return json.loads(json.dumps(seen.results[action]))
        return {"summary": f"SYNTHETIC {action}", "confidence": 0.5,
                "_meta": {"model_used": "synthetic-model", "processing_time_ms": 7, "status": "ok"}}

    async def _no_queue(**_kwargs):
        pass

    monkeypatch.setattr(document_extractor, "extract_text", _extract_text)
    monkeypatch.setattr(plan_enforcement, "check_ai_action_limit", _limit)
    monkeypatch.setattr(ai_engine, "process_document", _engine)
    from app.api import validation_routes
    monkeypatch.setattr(validation_routes, "auto_queue_output", _no_queue, raising=False)
    return seen


async def test_the_engine_receives_the_document_text(wired):
    user = _user()
    doc = _doc(user)
    db = _Session(doc)

    answer = await intel.auto_process_document(str(doc.id), db, user)

    assert [k["action_type"] for _a, k in wired.engine] == ALL_TYPES
    for args, kwargs in wired.engine:
        assert args == (), "the engine is called with named arguments only"
        assert kwargs["document_text"] == TEXT
        assert isinstance(kwargs["document_text"], str)
        assert kwargs["document_id"] == str(doc.id)
        assert kwargs["user_id"] == str(user.id)
    assert len(wired.reader) == 1, "the document is read once, not once per output"
    assert wired.reader[0][0] == doc.file_path
    assert wired.reader[0][2]["user_key"] == str(user.id)
    assert answer["generated"] == ALL_TYPES
    assert answer["status"] == "complete"
    assert doc.status == "processed"


async def test_saved_outputs_carry_the_engine_result_and_its_metadata(wired):
    user = _user()
    doc = _doc(user)
    db = _Session(doc)

    await intel.auto_process_document(str(doc.id), db, user)

    assert [o.action_type for o in db.outputs] == ALL_TYPES
    for out in db.outputs:
        body = json.loads(out.content)
        assert body["summary"] == f"SYNTHETIC {out.action_type}"
        assert "_meta" not in body
        assert out.model_used == "synthetic-model"
        assert out.processing_time_ms == 7
        assert out.user_id == user.id and out.document_id == doc.id


async def test_an_engine_error_result_is_not_saved_and_not_reported_as_done(wired):
    user = _user()
    doc = _doc(user)
    db = _Session(doc)
    failed = {"summary": "AI processing encountered an error. Please try again or contact support.",
              "confidence": 0, "_meta": {"model_used": "none", "status": "error", "error": "synthetic"}}
    wired.results = {"actions": failed, "brief": failed}

    answer = await intel.auto_process_document(str(doc.id), db, user)

    assert answer["generated"] == ["summary", "insights", "email"]
    assert answer["status"] == "partial"
    assert answer["all_complete"] is False
    assert [o.action_type for o in db.outputs] == ["summary", "insights", "email"]
    assert all("encountered an error" not in o.content for o in db.outputs)


async def test_when_every_output_fails_nothing_is_saved_and_the_document_is_not_marked(wired):
    user = _user()
    doc = _doc(user)
    db = _Session(doc)
    failed = {"summary": "x", "confidence": 0, "_meta": {"status": "error"}}
    wired.results = {t: failed for t in ALL_TYPES}

    answer = await intel.auto_process_document(str(doc.id), db, user)

    assert answer["generated"] == [] and answer["status"] == "partial"
    assert db.outputs == []
    assert doc.status == "uploaded"


async def test_the_real_engine_is_never_handed_anything_but_text(monkeypatch, wired):
    """Same run with the real engine entry point in place and only the model
    call replaced: the text reaches the model prompt, and no output holds the
    engine's error result."""
    monkeypatch.undo()
    prompts = []

    async def _extract_text(file_path, file_type=None, **kwargs):
        return TEXT

    async def _limit(db, user_id, plan):
        pass

    async def _model(model_type, system_prompt, user_prompt):
        prompts.append(user_prompt)
        return json.dumps({"summary": "SYNTHETIC MODEL ANSWER", "confidence": 0.9, "tasks": [],
                           "decisions": [], "follow_ups": []})

    async def _log(**_kwargs):
        pass

    monkeypatch.setattr(document_extractor, "extract_text", _extract_text)
    monkeypatch.setattr(plan_enforcement, "check_ai_action_limit", _limit)
    monkeypatch.setattr(ai_engine, "_call_model", _model)
    monkeypatch.setattr(ai_engine, "log_ai_request", _log)
    user = _user()
    doc = _doc(user)
    db = _Session(doc)

    answer = await intel.auto_process_document(str(doc.id), db, user)

    assert answer["generated"] == ALL_TYPES
    assert len(prompts) == 5
    assert all("SYNTHETIC-AUTO-PROCESS-TEXT" in p for p in prompts)
    assert all("encountered an error" not in o.content for o in db.outputs)
    assert all("SYNTHETIC MODEL ANSWER" in o.content for o in db.outputs)


async def test_nothing_is_read_or_generated_when_every_output_exists(wired):
    user = _user()
    doc = _doc(user)
    existing = [types.SimpleNamespace(action_type=t) for t in ALL_TYPES]
    db = _Session(doc, existing)

    answer = await intel.auto_process_document(str(doc.id), db, user)

    assert wired.reader == [] and wired.engine == [] and wired.plan == []
    assert answer["generated"] == [] and answer["skipped"] == ALL_TYPES
    assert answer["status"] == "complete"


async def test_only_missing_outputs_are_generated(wired):
    user = _user()
    doc = _doc(user)
    db = _Session(doc, [types.SimpleNamespace(action_type="summary"),
                        types.SimpleNamespace(action_type="email")])

    answer = await intel.auto_process_document(str(doc.id), db, user)

    assert [k["action_type"] for _a, k in wired.engine] == ["actions", "insights", "brief"]
    assert answer["skipped"] == ["summary", "email"]
    assert answer["status"] == "complete"


async def test_the_plan_limit_is_checked_before_the_document_is_read(wired, monkeypatch):
    async def _over(db, user_id, plan):
        raise HTTPException(403, {"error": "Monthly AI action limit reached"})

    monkeypatch.setattr(plan_enforcement, "check_ai_action_limit", _over)
    user = _user()
    doc = _doc(user)
    db = _Session(doc)

    with pytest.raises(HTTPException) as refused:
        await intel.auto_process_document(str(doc.id), db, user)

    assert refused.value.status_code == 403
    assert wired.reader == [] and wired.engine == [] and db.outputs == []


async def test_a_document_with_no_readable_text_is_refused_without_calling_the_engine(wired):
    wired.text = "   short   "
    user = _user()
    doc = _doc(user)
    db = _Session(doc)

    with pytest.raises(HTTPException) as refused:
        await intel.auto_process_document(str(doc.id), db, user)

    assert refused.value.status_code == 400
    assert wired.engine == [] and db.outputs == []
    assert doc.status == "uploaded"


async def test_a_typed_reader_outcome_is_answered_as_such(wired):
    wired.reader_error = DocumentExtractionError(PdfStatus.UNSUPPORTED_CONTENT)
    user = _user()
    doc = _doc(user)
    db = _Session(doc)

    response = await intel.auto_process_document(str(doc.id), db, user)

    assert response.status_code == wired.reader_error.http_status
    body = json.loads(response.body)
    assert body["code"] == "DOCUMENT_UNSUPPORTED_CONTENT"
    assert wired.engine == [] and db.outputs == []


async def test_an_unexpected_reader_failure_is_a_fixed_500(wired):
    wired.reader_error = RuntimeError("SYNTHETIC-SECRET-PATH C:/x/y")
    user = _user()
    doc = _doc(user)
    db = _Session(doc)

    with pytest.raises(HTTPException) as refused:
        await intel.auto_process_document(str(doc.id), db, user)

    assert refused.value.status_code == 500
    assert "SYNTHETIC-SECRET-PATH" not in str(refused.value.detail)
    assert wired.engine == []


async def test_another_users_or_a_missing_document_is_not_found(wired):
    user = _user()
    db = _Session(None)

    with pytest.raises(HTTPException) as refused:
        await intel.auto_process_document(str(uuid.uuid4()), db, user)

    assert refused.value.status_code == 404
    assert wired.reader == [] and wired.engine == []

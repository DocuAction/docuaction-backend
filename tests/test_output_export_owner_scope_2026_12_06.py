"""Owner scope on output export and on the document-keyed intelligence routes.

An output or document is served only to the user it belongs to. Anyone else,
whatever their role, gets the same answer as for an id that does not exist.
All data here is synthetic and lives inside a transaction that is rolled back.
"""

from __future__ import annotations

import json
import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from app.api import export as export_api
from app.api import intelligence_routes as intel
from app.models.database import Document, Output, User
from rce_traceability_support import rolled_back_db  # noqa: F401  (fixture)

pytestmark = pytest.mark.regression

MARKER = "SYNTHETIC-OWNER-ONLY-SUMMARY-7f3a"
FORMATS = ["txt", "pdf", "docx"]
SYNTHETIC_DOCUMENT_TEXT = "SYNTHETIC OWNER DOCUMENT TEXT " * 20


async def _user(db, label, role="contributor"):
    user = User(id=uuid.uuid4(), role=role, password_hash="x" * 60,
                email=f"export-scope-{label}-{uuid.uuid4().hex[:8]}@synthetic-test.docuaction.invalid",
                full_name=f"SYNTHETIC {label}")
    db.add(user)
    await db.flush()
    return user


async def _legacy_tables(db):
    """`documents` and `outputs` are created by application startup, not by a
    migration, so a migrated-only database does not have them. Created here
    inside the outer transaction when missing, and rolled back with it."""
    connection = await db.connection()
    await connection.run_sync(lambda sync: Document.metadata.create_all(
        sync, tables=[Document.__table__, Output.__table__], checkfirst=True))


async def _seed(db):
    """An owner with one document and one output, another user, and an admin."""
    await _legacy_tables(db)
    owner = await _user(db, "owner")
    other = await _user(db, "other")
    admin = await _user(db, "admin", role="admin")
    doc = Document(id=uuid.uuid4(), user_id=owner.id, filename="synthetic-owner-file.txt",
                   file_path="synthetic/not-on-disk.txt", file_type="txt", status="uploaded")
    db.add(doc)
    await db.flush()
    out = Output(id=uuid.uuid4(), document_id=doc.id, user_id=owner.id, action_type="summary",
                 content=json.dumps({"summary": MARKER}), model_used="synthetic", confidence=0.5)
    db.add(out)
    await db.flush()
    return owner, other, admin, doc, out


async def _body(response) -> bytes:
    return b"".join([chunk async for chunk in response.body_iterator])


def _without_correlation(payload):
    return {k: v for k, v in payload.items() if k != "correlation_id"}


# ── GET /api/export/{output_id}/{format} ─────────────────────────────────────

@pytest.mark.parametrize("fmt", FORMATS)
async def test_the_owner_can_export_their_output(rolled_back_db, fmt):
    db = rolled_back_db
    owner, _other, _admin, _doc, out = await _seed(db)
    response = await export_api.export_output(str(out.id), fmt, db, user=owner)
    body = await _body(response)
    assert response.status_code == 200
    assert body
    if fmt == "txt":
        assert MARKER in body.decode("utf-8")


@pytest.mark.parametrize("fmt", FORMATS)
@pytest.mark.parametrize("who", ["other", "admin"])
async def test_export_of_another_users_output_is_not_found(rolled_back_db, fmt, who):
    db = rolled_back_db
    _owner, other, admin, _doc, out = await _seed(db)
    caller = other if who == "other" else admin
    with pytest.raises(HTTPException) as refused:
        await export_api.export_output(str(out.id), fmt, db, user=caller)
    with pytest.raises(HTTPException) as unknown:
        await export_api.export_output(str(uuid.uuid4()), fmt, db, user=caller)
    assert refused.value.status_code == 404
    # Same answer as for an id that does not exist, and nothing of the content.
    assert refused.value.detail == unknown.value.detail == "Output not found"
    assert MARKER not in str(refused.value.detail)


async def test_the_owner_scope_does_not_change_the_unsupported_format_answer(rolled_back_db):
    db = rolled_back_db
    owner, _other, _admin, _doc, out = await _seed(db)
    with pytest.raises(HTTPException) as exc:
        await export_api.export_output(str(out.id), "csv", db, user=owner)
    assert exc.value.status_code == 400


# ── GET /api/intelligence/document/{document_id} ─────────────────────────────

async def test_the_owner_sees_their_document_and_its_outputs(rolled_back_db):
    db = rolled_back_db
    owner, _other, _admin, doc, out = await _seed(db)
    payload = await intel.get_document_outputs(str(doc.id), db, user=owner)
    assert payload["document_name"] == "synthetic-owner-file.txt"
    assert payload["document_status"] == "uploaded"
    assert payload["outputs"]["summary"]["id"] == str(out.id)


@pytest.mark.parametrize("who", ["other", "admin"])
async def test_another_users_document_reads_as_one_that_does_not_exist(rolled_back_db, who):
    db = rolled_back_db
    _owner, other, admin, doc, _out = await _seed(db)
    caller = other if who == "other" else admin
    unknown_id = str(uuid.uuid4())
    refused = await intel.get_document_outputs(str(doc.id), db, user=caller)
    unknown = await intel.get_document_outputs(unknown_id, db, user=caller)
    assert refused["document_name"] == "Unknown"
    assert refused["document_status"] == "unknown"
    assert refused["outputs"] == {} and refused["outputs_count"] == 0
    assert "synthetic-owner-file" not in json.dumps(refused)
    assert MARKER not in json.dumps(refused)
    refused["document_id"] = unknown["document_id"] = "-"
    assert _without_correlation(refused) == _without_correlation(unknown)


# ── POST /api/intelligence/auto-process/{document_id} ────────────────────────

@pytest.fixture
def engine_calls(monkeypatch):
    """Replace the processing engine: no model, no network, calls recorded."""
    calls = []

    async def _fake_engine(*args, **kwargs):
        calls.append((args, kwargs))
        return {"summary": "synthetic engine result", "confidence": 0.5,
                "model_used": "synthetic", "processing_time_ms": 1}

    async def _no_queue(**kwargs):
        return None

    async def _synthetic_text(file_path, file_type=None, **kwargs):
        # The seeded document has no file on disk; the route reads its text
        # before it calls the engine.
        return SYNTHETIC_DOCUMENT_TEXT

    from app.api import validation_routes
    from app.services import ai_engine, document_extractor
    monkeypatch.setattr(document_extractor, "extract_text", _synthetic_text)
    # The route is not available in this release; these tests hold its owner
    # scope for when it is, so they turn it on for themselves.
    monkeypatch.setattr(intel, "AUTO_PROCESS_AVAILABLE", True)
    monkeypatch.setattr(ai_engine, "process_document", _fake_engine)
    monkeypatch.setattr(validation_routes, "auto_queue_output", _no_queue)
    return calls


async def _output_count(db, document_id):
    return (await db.execute(select(func.count()).select_from(Output).where(
        Output.document_id == document_id))).scalar_one()


async def _document_status(db, document_id):
    return (await db.execute(select(Document.status).where(
        Document.id == document_id))).scalar_one()


async def test_the_owner_can_auto_process_their_document(rolled_back_db, engine_calls):
    db = rolled_back_db
    owner, _other, _admin, doc, _out = await _seed(db)
    doc_id = doc.id
    result = await intel.auto_process_document(str(doc_id), db, user=owner)
    assert result["skipped"] == ["summary"]
    assert sorted(result["generated"]) == ["actions", "brief", "email", "insights"]
    assert len(engine_calls) == 4
    assert all(kwargs["document_text"] == SYNTHETIC_DOCUMENT_TEXT for _args, kwargs in engine_calls)
    assert await _output_count(db, doc_id) == 5
    assert await _document_status(db, doc_id) == "processed"


@pytest.mark.parametrize("who", ["other", "admin"])
async def test_auto_process_of_another_users_document_is_not_found_and_changes_nothing(
        rolled_back_db, engine_calls, who):
    db = rolled_back_db
    _owner, other, admin, doc, _out = await _seed(db)
    doc_id = doc.id
    caller = other if who == "other" else admin
    with pytest.raises(HTTPException) as refused:
        await intel.auto_process_document(str(doc_id), db, user=caller)
    with pytest.raises(HTTPException) as unknown:
        await intel.auto_process_document(str(uuid.uuid4()), db, user=caller)
    assert refused.value.status_code == 404
    assert refused.value.detail == unknown.value.detail == "Document not found"
    assert engine_calls == []
    assert await _output_count(db, doc_id) == 1
    assert await _document_status(db, doc_id) == "uploaded"


# ── No session at all (no database needed) ───────────────────────────────────

@pytest.mark.parametrize("method,path", [
    ("get", f"/api/export/{uuid.uuid4()}/txt"),
    ("get", f"/api/export/{uuid.uuid4()}/pdf"),
    ("get", f"/api/export/{uuid.uuid4()}/docx"),
    ("get", f"/api/intelligence/document/{uuid.uuid4()}"),
    ("post", f"/api/intelligence/auto-process/{uuid.uuid4()}"),
])
def test_a_request_without_a_session_is_refused(client, method, path):
    response = getattr(client, method)(path)
    assert response.status_code in (401, 403)
    assert MARKER not in response.text

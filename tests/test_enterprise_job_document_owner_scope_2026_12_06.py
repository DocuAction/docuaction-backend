"""POST /api/enterprise/jobs/create reads only the caller's own document.

A document id that belongs to another user is handled exactly like an id that
does not exist: no context row is created from it and none of its fields are
copied anywhere.

The route function is called directly. The session here is in memory, but it
answers each document query by applying the conditions the route actually put
in the statement, so the test fails if the owner condition is missing.
"""

from __future__ import annotations

import types
import uuid

import pytest

from app.api import enterprise_routes as ent
from app.models.database import Document
from app.models.enterprise_models import Context, ProcessJob

pytestmark = [pytest.mark.regression, pytest.mark.security]

OWNER_FILE = "SYNTHETIC-OWNER-ONLY-FILENAME-5c1e.txt"


class _Result:
    def __init__(self, one=None):
        self._one = one

    def scalar_one_or_none(self):
        return self._one


class _Session:
    def __init__(self, documents):
        self.documents = list(documents)
        self.added = []
        self.document_statements = []

    async def execute(self, statement, *_args, **_kwargs):
        tables = {t.name for t in statement.get_final_froms()}
        if tables != {"documents"}:
            return _Result(None)
        compiled = statement.compile()
        self.document_statements.append(str(compiled))
        conditions = {}
        for clause in statement.whereclause.clauses if hasattr(statement.whereclause, "clauses") \
                else [statement.whereclause]:
            conditions[clause.left.name] = clause.right.value
        matches = [d for d in self.documents
                   if all(str(getattr(d, col)) == str(val) for col, val in conditions.items())]
        return _Result(matches[0] if matches else None)

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        pass

    def of(self, kind):
        return [o for o in self.added if isinstance(o, kind)]


def _user(tenant):
    return types.SimpleNamespace(id=uuid.uuid4(), tenant_id=tenant, plan="free", company="SYNTHETIC",
                                 email=f"{tenant}@synthetic-test.docuaction.invalid")


def _world():
    owner, other = _user("tenant-owner"), _user("tenant-other")
    doc = Document(id=uuid.uuid4(), user_id=owner.id, filename=OWNER_FILE,
                   file_path="synthetic/not-on-disk.txt", file_type="txt", status="uploaded")
    return owner, other, doc


async def test_the_owner_gets_a_context_for_their_document():
    owner, _other, doc = _world()
    db = _Session([doc])

    answer = await ent.create_job(ent.JobCreate(document_id=str(doc.id)), db, owner)

    contexts = db.of(Context)
    assert len(contexts) == 1
    assert contexts[0].source_name == OWNER_FILE
    assert contexts[0].source_id == str(doc.id)
    assert contexts[0].tenant_id == "tenant-owner"
    assert answer["context_id"] == contexts[0].id
    assert answer["status"] == "pending"


async def test_another_users_document_id_creates_no_context():
    _owner, other, doc = _world()
    db = _Session([doc])

    answer = await ent.create_job(ent.JobCreate(document_id=str(doc.id)), db, other)

    assert db.of(Context) == []
    assert answer["context_id"] is None
    for row in db.added:
        for value in vars(row).values():
            assert OWNER_FILE not in str(value)


async def test_another_users_document_id_is_answered_like_an_unknown_id():
    _owner, other, doc = _world()
    for_theirs = _Session([doc])
    for_unknown = _Session([doc])

    theirs = await ent.create_job(ent.JobCreate(document_id=str(doc.id)), for_theirs, other)
    unknown = await ent.create_job(ent.JobCreate(document_id=str(uuid.uuid4())), for_unknown, other)

    def shape(answer):
        return {k: v for k, v in answer.items() if k not in ("job_id", "idempotency_key")}

    assert shape(theirs) == shape(unknown)
    assert sorted(type(r).__name__ for r in for_theirs.added) == \
        sorted(type(r).__name__ for r in for_unknown.added)
    assert len(for_theirs.of(ProcessJob)) == 1


async def test_the_document_query_names_the_owner():
    owner, _other, doc = _world()
    db = _Session([doc])

    await ent.create_job(ent.JobCreate(document_id=str(doc.id)), db, owner)

    assert len(db.document_statements) == 1
    where = db.document_statements[0].split("WHERE", 1)[1]
    assert "documents.id" in where and "documents.user_id" in where


async def test_a_job_without_a_document_makes_no_document_query():
    owner, _other, doc = _world()
    db = _Session([doc])

    answer = await ent.create_job(ent.JobCreate(), db, owner)

    assert db.document_statements == []
    assert answer["context_id"] is None

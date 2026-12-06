"""Creating a COR-directed priority case stamps its assignment time.

`create_priority_review` is what `POST /priority/create` calls. This runs it to
completion with a stand-in session, so the line that reads the clock executes.
No database and no network; the data is synthetic.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from app.Tefca import review_engine
from app.Tefca.models import CaseStatus, TEFCAPriorityCase

pytestmark = pytest.mark.regression


class _Session:
    def __init__(self):
        self.added = []
        self.flushed = 0

    def add(self, row):
        self.added.append(row)

    async def flush(self):
        self.flushed += 1


async def test_a_priority_case_is_created_with_its_assignment_time():
    db = _Session()
    before = datetime.utcnow()
    case = await review_engine.create_priority_review(
        db, cor_reference="SYNTHETIC-COR-001",
        issue_description="SYNTHETIC issue description",
        qhin="SYNTHETIC QHIN", assigned_by="synthetic@synthetic-test.docuaction.invalid")
    after = datetime.utcnow()

    assert isinstance(case, TEFCAPriorityCase)
    assert db.added == [case] and db.flushed == 1
    assert case.cor_reference == "SYNTHETIC-COR-001"
    assert case.case_status == CaseStatus.ASSIGNED
    # The column is a plain DateTime holding UTC, like the rest of this model:
    # a naive value, taken at the time of the call.
    assert isinstance(case.assigned_date, datetime)
    assert case.assigned_date.tzinfo is None
    assert before - timedelta(seconds=1) <= case.assigned_date <= after + timedelta(seconds=1)


def test_the_engine_module_has_the_clock_it_uses():
    assert review_engine.datetime is datetime

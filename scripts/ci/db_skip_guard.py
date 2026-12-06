#!/usr/bin/env python
"""Fail a full-suite DATABASE job when a test was skipped for want of a database.

WHY THIS EXISTS
    The no-database `pytest` job skips every database-backed test with an explicit
    reason and stays green; that is by design there. In a job that PROVIDES a database
    the same skip means the test did not run although it could have, and a green result
    would be untrue. scripts/ci_skip_guard.py already enforces "no skip at all" for the
    hand-listed isolation job; the full suite legitimately skips for reasons that have
    nothing to do with a database (the frontend repository is not checked out, no Azure
    storage account, ...), so this guard classifies every skip instead:

      DATABASE reason      -> failure. Always. The database is configured in this job.
      known non-database   -> reported, grouped by reason, never hidden.
      anything else        -> failure, until someone classifies the reason below. A
                              reworded or brand-new skip can therefore never slip
                              through as green by not matching a pattern.

    Matching is case-insensitive and runs over the skip message AND the skip text, and
    over every <skipped> element of a test (pytest records a skip raised during
    teardown as a second element on a test whose call passed).

USAGE
    python scripts/ci/db_skip_guard.py results.xml [more.xml ...]
    exit 0 = no database-reason and no unclassified skips; exit 1 otherwise.
"""
from __future__ import annotations

import re
import sys
import xml.etree.ElementTree as ET

# JUnit files are parsed with defusedxml (pinned in requirements.txt), not the
# standard-library parser. `ET` above is kept for type names only.
from defusedxml.ElementTree import parse as _parse_xml
from collections import Counter, defaultdict

#: A skip whose reason matches any of these was caused by the database (or its roles,
#: driver or superuser URL) not being available to the test.
DATABASE_REASONS = [
    r"no database",
    r"database reachable",
    r"sandbox database",
    r"needs a database",
    r"needs \S+/\S+ roles",
    r"docuaction_owner",
    r"psycopg",
    r"asyncpg",
    r"CONV_SUPERUSER_URL",
    r"superuser test DB",
    r"connect call failed",
    r"connection refused",
    r"could not connect",
    r"DATABASE_URL",
]

#: Reasons that are NOT about a database. Each entry: pattern -> why the skip is expected
#: in this job. Adding one is a reviewed change.
NON_DATABASE_REASONS = {
    r"frontend (source|sources|screen|checkout)\b.*not (present|beside)":
        "the frontend is a separate repository and is not checked out in backend CI",
    r"is not in this checkout: the frontend is a separate repository":
        "the frontend is a separate repository and is not checked out in backend CI",
    r"REPORT_ARTIFACT_AZURE_ACCOUNT":
        "no Azure storage account in CI; the Azure artifact backend is not exercised",
    r"could not import 'jose":
        "python-jose is not a dependency of this application (pytest.importorskip)",
    r"BULLETIN_AUTH_ENABLED":
        "the Bulletin auth guard is off by default; these tests cover the enabled case only",
    r"viewer is the lowest role":
        "parametrised role-matrix case with nothing to assert",
    r"no briefing matches this getter's window":
        "data-dependent Bulletin case with nothing to assert",
    r"live run needs DEMO_EMAIL":
        "live demo run against a deployed environment; never in CI",
    r"PDF engine is available here":
        "asserts the failure reason only where the PDF engine is ABSENT",
    r"requires the populated (DEV|development)( evidence)? dataset":
        "asserts on rows that exist only in the populated DEV dataset; cannot run on an empty "
        "disposable database and is NOT verified in CI",
    r"no delivery ingested on this deployment|no Area 1 rows (present|to exercise)":
        "needs delivery rows that already exist on a populated deployment; cannot run on an empty "
        "disposable database and is NOT verified in CI",
    r"no AVAILABLE review case in this database to test against":
        "needs a pre-existing review case the test does not seed; cannot run on an empty "
        "disposable database and is NOT verified in CI",
    r"WeasyPrint is available on this host":
        "asserts the fallback only where WeasyPrint is ABSENT",
}

_DB = [re.compile(p, re.I) for p in DATABASE_REASONS]
_OK = [(re.compile(p, re.I), why) for p, why in NON_DATABASE_REASONS.items()]


def test_id(case: ET.Element) -> str:
    parts = case.get("classname", "").split(".")
    module: list[str] = []
    cls: list[str] = []
    for part in parts:
        (cls if (module and part[:1].isupper()) else module).append(part)
    return "::".join(["/".join(module) + ".py", *cls, case.get("name", "")])


def classify(reason: str) -> tuple[str, str]:
    """('database' | 'non-database' | 'unclassified', matched pattern or '')."""
    for rx in _DB:
        if rx.search(reason):
            return "database", rx.pattern
    for rx, _why in _OK:
        if rx.search(reason):
            return "non-database", rx.pattern
    return "unclassified", ""


def skips(paths: list[str]) -> list[tuple[str, str]]:
    out = []
    for path in paths:
        for case in _parse_xml(path).getroot().iter("testcase"):
            for sk in case.findall("skipped"):
                if sk.get("type") == "pytest.xfail":
                    continue
                reason = " | ".join(x for x in [sk.get("message") or "", (sk.text or "").strip()] if x)
                out.append((test_id(case), " ".join(reason.split())))
    return out


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("usage: db_skip_guard.py <junit.xml> [...]", file=sys.stderr)
        return 2
    found = skips(argv[1:])
    by_kind: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for tid, reason in found:
        by_kind[classify(reason)[0]].append((tid, reason))

    grouped = Counter(classify(r)[1] for _t, r in by_kind["non-database"])
    for pattern, n in grouped.most_common():
        print(f"::notice::{n} skip(s) for a non-database reason: {NON_DATABASE_REASONS[pattern]}")
    for tid, reason in by_kind["database"]:
        print(f"::error::skipped for want of a database in a job that provides one: {tid} -- {reason[:300]}")
    for tid, reason in by_kind["unclassified"]:
        print(f"::error::skip with an unclassified reason (classify it in scripts/ci/db_skip_guard.py): "
              f"{tid} -- {reason[:300]}")
    print(f"skips: {len(found)} total; {len(by_kind['non-database'])} non-database, "
          f"{len(by_kind['database'])} database-reason, {len(by_kind['unclassified'])} unclassified")
    return 1 if (by_kind["database"] or by_kind["unclassified"]) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

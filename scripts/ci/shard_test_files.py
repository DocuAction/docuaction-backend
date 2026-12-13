#!/usr/bin/env python
"""Print the test files that belong to one shard of the full-suite database job.

WHY THIS EXISTS
    pr-tests.yml's isolation-postgres job runs a hand-maintained file list. Every
    database-backed test file that nobody remembered to add to that list was only ever
    collected by the no-database `pytest` job, where it skips with "No database
    reachable" and the run stays green. The db-full-suite job closes that by running
    EVERY test file against a disposable PostgreSQL, so a new file is covered the moment
    it exists. This script only decides which shard a file runs in.

HOW A FILE IS ASSIGNED
    crc32(posix path) % total. Stable across runs and machines, independent of how many
    other files exist, no state to maintain. Files stay whole (never split across
    shards) and each shard runs its files in sorted order.

WHAT IS LEFT OUT, AND WHY IT IS STILL COVERED
    COVERED_BY_OTHER_JOB lists files that need something the shard does not provide (a
    live HTTP server on 127.0.0.1:8103) and that a dedicated job already runs against
    its own disposable database. scripts/ci/test_inventory.py --require-executed fails
    the workflow if any collected test is executed by no job at all, so an entry here
    cannot silently become "never run".

USAGE
    python scripts/ci/shard_test_files.py --shard 0 --total 4      # one line, space separated
    python scripts/ci/shard_test_files.py --all                    # every file, with its shard
"""
from __future__ import annotations

import argparse
import pathlib
import sys
import zlib

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]

#: file -> the job that runs it instead (see pr-tests.yml).
COVERED_BY_OTHER_JOB = {
    "tests/test_qa_approval_route_level_2026_10_03.py": "journey-live",
    "tests/test_shadow_real_v4_candidate_2026_10_03.py": "journey-live",
    "tests/test_workflow_proof_2026_10_03.py": "journey-live",
    "tests/test_journey_iqvia_live_2026_10_04.py": "journey-live",
    "tests/test_journey_qa_live_2026_10_04.py": "journey-live",
    "tests/test_journey_reporting_live_2026_10_04.py": "journey-live",
}

#: Files that must each run in a process of their own, still inside their shard and
#: still against the shard's services. The convergence / managed-migration fixtures
#: build a legacy database on the pristine cluster and point the process at it; run
#: in the shared shard process they failed themselves ("relation rce_source_intakes
#: does not exist") and left every later file in the shard pointing at a database that
#: no longer existed (run 47615120308, shard 2: 50 setup errors in 9 other files). Their
#: own workflow, convergence-fixture.yml, has always run them as a separate process.
OWN_PROCESS = {
    "tests/test_prod_convergence_integration.py",
    "tests/test_prod_managed_migration_integration.py",
    "tests/test_prod_managed_20260903_integration.py",
    "tests/test_sod_ownership_convergence_2026_10_12.py",
}

#: Test files that live beside application code. They are not under pytest.ini's
#: `testpaths`, so nothing collected them before; they run in their own pytest process
#: (they put their package directory on sys.path) rather than inside a shard.
APP_TREE_ROOT = "app"


def suite_files() -> list[str]:
    """Every tests/**/test_*.py, as posix paths relative to the repository root."""
    return sorted(p.relative_to(REPO_ROOT).as_posix() for p in (REPO_ROOT / "tests").rglob("test_*.py"))


def app_tree_files() -> list[str]:
    return sorted(p.relative_to(REPO_ROOT).as_posix() for p in (REPO_ROOT / APP_TREE_ROOT).rglob("test_*.py"))


def shard_of(path: str, total: int) -> int:
    return zlib.crc32(path.encode("utf-8")) % total


def shard_files(shard: int, total: int, own_process: bool = False) -> list[str]:
    return [f for f in suite_files()
            if f not in COVERED_BY_OTHER_JOB and shard_of(f, total) == shard and (f in OWN_PROCESS) == own_process]


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--shard", type=int)
    ap.add_argument("--total", type=int, default=4)
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--app-tree", action="store_true", help="print the test files under app/")
    ap.add_argument("--own-process", action="store_true",
                    help="print this shard's OWN_PROCESS files instead (may be empty)")
    args = ap.parse_args(argv)

    missing = sorted(f for f in [*COVERED_BY_OTHER_JOB, *OWN_PROCESS] if not (REPO_ROOT / f).exists())
    if missing:
        print("::error::COVERED_BY_OTHER_JOB / OWN_PROCESS names file(s) that no longer exist: " + ", ".join(missing),
              file=sys.stderr)
        return 1
    if args.app_tree:
        print(" ".join(app_tree_files()))
        return 0
    if args.all:
        for f in suite_files():
            where = COVERED_BY_OTHER_JOB.get(f) or f"shard {shard_of(f, args.total)}/{args.total}"
            print(f"{where}\t{f}")
        return 0
    if args.shard is None or not 0 <= args.shard < args.total:
        print("--shard must be in [0, --total)", file=sys.stderr)
        return 2
    if args.own_process:
        print(" ".join(shard_files(args.shard, args.total, own_process=True)))
        return 0
    files = shard_files(args.shard, args.total)
    if not files:
        print(f"::error::shard {args.shard}/{args.total} is empty", file=sys.stderr)
        return 1
    print(" ".join(files))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

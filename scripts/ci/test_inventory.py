#!/usr/bin/env python
"""Collected-versus-executed test inventory across CI jobs, one row per unique test.

WHY THIS EXISTS
    "N passed, M skipped" per job cannot answer the question that matters: is there a
    test that NO job ever executes? A test skipped in the no-database job and absent
    from every database job is green everywhere and run nowhere. This script joins the
    JUnit files of every job on the test id, without double counting, and derives for
    each test one of:

      executed somewhere       its call phase ran (passed, failed or errored) in >= 1 job
      skipped everywhere       collected, and skipped in every job that collected it
      not collected by any job a test file on disk that no job's JUnit mentions

INPUTS
    --junit JOB=PATH   repeatable; several files may share one JOB (shards).
    --log JOB=PATH     optional `pytest -v` log of JOB. JUnit records a skip raised
                       during TEARDOWN on a test whose call PASSED as a plain <skipped>;
                       only the verbose log ("PASSED" then "SKIPPED" for one id) tells
                       the two apart. Without a log such a test is reported as skipped.
    --root DIR         repository root, used to find test files nobody collected.

OUTPUTS
    --csv PATH, --md PATH. Exit code is 0 unless --require-executed is given and a
    collected test is executed nowhere for a reason db_skip_guard does not classify as
    non-database.
"""
from __future__ import annotations

import argparse
import ast
import csv
import pathlib
import re
import sys
# JUnit files are parsed with defusedxml (pinned in requirements.txt), not the
# standard-library parser.
from defusedxml.ElementTree import parse as _parse_xml
from collections import Counter, defaultdict

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import db_skip_guard  # noqa: E402

RAN = {"passed", "failed", "error"}
#: A parametrised id that embeds a uuid4 generated at import time differs in every
#: process; normalised so the same test in two jobs is ONE row, not two.
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def _norm(name: str) -> str:
    return _UUID.sub("<uuid>", name)

_LOG_LINE = re.compile(
    r"^(?:[^\t]*\t[^\t]*\t\S+ )?((?:tests|app)/\S+?\.py::.*?) (PASSED|SKIPPED|FAILED|ERROR|XFAIL|XPASS)\s+\[ *\d+%\]")


def read_junit(path: str) -> dict[tuple[str, str], dict]:
    out: dict[tuple[str, str], dict] = {}
    for case in _parse_xml(path).getroot().iter("testcase"):
        tid = db_skip_guard.test_id(case)
        file, _, name = tid.partition("::")
        name = _norm(name)
        base, n = name, 1
        while (file, name) in out:          # ids that differed only by a uuid
            n += 1
            name = f"{base}#{n}"
        outcome, reasons = "passed", []
        if case.find("failure") is not None:
            outcome = "failed"
            reasons.append(case.find("failure").get("message") or "")
        elif case.find("error") is not None:
            outcome = "error"
            reasons.append(case.find("error").get("message") or "")
        skipped = case.findall("skipped")
        if skipped:
            if outcome == "passed":
                outcome = "xfailed" if skipped[0].get("type") == "pytest.xfail" else "skipped"
            reasons.extend(sk.get("message") or (sk.text or "") for sk in skipped)
        # The FIRST reason is why the test did not run; a later one is a teardown skip.
        out[(file, name)] = {"outcome": outcome, "first_reason": reasons[0] if reasons else "",
                             "reason": " || ".join(dict.fromkeys(" ".join(r.split())[:240] for r in reasons if r))}
    return out


def read_log(path: str) -> dict[str, list[str]]:
    seq: dict[str, list[str]] = defaultdict(list)
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            m = _LOG_LINE.match(line.rstrip("\n").lstrip("﻿"))
            if m:
                seq[_norm(m.group(1))].append(m.group(2))
    return seq


def static_test_count(path: pathlib.Path) -> int:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
    except SyntaxError:
        return -1
    return sum(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test_")
               for n in ast.walk(tree))


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--junit", action="append", default=[], metavar="JOB=PATH")
    ap.add_argument("--log", action="append", default=[], metavar="JOB=PATH")
    ap.add_argument("--root", default=".")
    ap.add_argument("--csv")
    ap.add_argument("--md")
    ap.add_argument("--title", default="Test inventory: collected versus executed")
    ap.add_argument("--require-executed", action="store_true")
    args = ap.parse_args(argv)

    jobs: list[str] = []
    results: dict[tuple[str, str], dict[str, dict]] = defaultdict(dict)
    for spec in args.junit:
        job, _, path = spec.partition("=")
        if job not in jobs:
            jobs.append(job)
        for key, rec in read_junit(path).items():
            if job in results[key]:
                print(f"::warning::{job} reports {key[0]}::{key[1]} more than once; keeping the first")
                continue
            results[key][job] = rec
    for spec in args.log:
        job, _, path = spec.partition("=")
        for nodeid, seq in read_log(path).items():
            file, _, name = nodeid.partition("::")
            rec = results.get((file, name), {}).get(job)
            if rec and rec["outcome"] == "skipped" and seq[:1] == ["PASSED"]:
                rec["outcome"] = "passed"
                rec["reason"] = "call PASSED; skip raised in teardown: " + rec["reason"]

    rows = []
    for (file, name), per_job in sorted(results.items()):
        outcomes = {j: per_job[j]["outcome"] for j in jobs if j in per_job}
        ran_in = [j for j, o in outcomes.items() if o in RAN]
        status = "executed somewhere" if ran_in else "skipped everywhere"
        reasons = "; ".join(f"{j}: {per_job[j]['reason']}" for j in jobs
                            if j in per_job and per_job[j]["reason"] and per_job[j]["outcome"] not in ("passed",))
        skip_kind = ""
        if not ran_in:
            # The no-database job says "no database" for every database-backed test; a job
            # that HAS a database gives the real reason, so the most specific class wins.
            kinds = {db_skip_guard.classify(per_job[j]["first_reason"])[0] for j in outcomes}
            skip_kind = next(k for k in ("non-database", "unclassified", "database") if k in kinds)
        rows.append({"file": file, "test": name, "collected_by": "+".join(outcomes),
                     **{f"outcome[{j}]": outcomes.get(j, "") for j in jobs},
                     "executed_in": "+".join(ran_in), "derived_status": status,
                     "never_executed_cause": skip_kind, "skip_or_failure_reason": reasons})

    collected_files = {r["file"] for r in rows}
    root = pathlib.Path(args.root)
    on_disk = sorted({p.relative_to(root).as_posix() for base in ("tests", "app") if (root / base).is_dir()
                      for p in (root / base).rglob("test_*.py")})
    for file in on_disk:
        if file not in collected_files:
            n = static_test_count(root / file)
            rows.append({"file": file, "test": f"(whole file; {n} test function(s) by static count)",
                         "collected_by": "", **{f"outcome[{j}]": "" for j in jobs}, "executed_in": "",
                         "derived_status": "not collected by any job", "never_executed_cause": "not collected",
                         "skip_or_failure_reason": ""})

    fields = ["file", "test", "collected_by", *[f"outcome[{j}]" for j in jobs], "executed_in",
              "derived_status", "never_executed_cause", "skip_or_failure_reason"]
    if args.csv:
        with open(args.csv, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=fields)
            w.writeheader()
            w.writerows(rows)

    tests = [r for r in rows if r["derived_status"] != "not collected by any job"]
    status = Counter(r["derived_status"] for r in rows)
    cause = Counter(r["never_executed_cause"] for r in tests if r["derived_status"] == "skipped everywhere")
    failing = [r for r in tests if any(r[f"outcome[{j}]"] in ("failed", "error") for j in jobs)]
    lines = [f"# {args.title}", "",
             f"- Unique tests collected by at least one job: **{len(tests)}** in {len(collected_files)} file(s)",
             f"- Executed at least once (call phase ran in some job): **{status['executed somewhere']}**",
             f"- Never executed (skipped in every job that collected them): **{status['skipped everywhere']}**",
             f"  - for want of a database: {cause['database']}",
             f"  - for a classified non-database reason: {cause['non-database']}",
             f"  - unclassified reason: {cause['unclassified']}",
             f"- Test files on disk that no job collected: **{status['not collected by any job']}**",
             f"- Tests with a failure or error in at least one job: **{len(failing)}**",
             f"- Reconciliation: {status['executed somewhere']} + {status['skipped everywhere']} = "
             f"{status['executed somewhere'] + status['skipped everywhere']} (must equal {len(tests)})", "",
             "## Per job", "", "| job | collected | passed | failed | error | skipped | xfailed |",
             "|---|---:|---:|---:|---:|---:|---:|"]
    for j in jobs:
        c = Counter(r[f"outcome[{j}]"] for r in tests if r[f"outcome[{j}]"])
        lines.append(f"| {j} | {sum(c.values())} | {c['passed']} | {c['failed']} | {c['error']} | "
                     f"{c['skipped']} | {c['xfailed']} |")
    lines += ["", "## Executed by exactly these jobs (unique tests)", "", "| executed in | tests |", "|---|---:|"]
    for combo, n in Counter(r["executed_in"] or "(none)" for r in tests).most_common():
        lines.append(f"| {combo} | {n} |")
    never = [r for r in tests if r["derived_status"] == "skipped everywhere"]
    if never:
        lines += ["", "## Never executed, by file", "", "| file | tests | cause |", "|---|---:|---|"]
        per_file = Counter((r["file"], r["never_executed_cause"]) for r in never)
        for (file, kind), n in sorted(per_file.items(), key=lambda kv: (-kv[1], kv[0])):
            lines.append(f"| {file} | {n} | {kind} |")
    uncollected = [r for r in rows if r["derived_status"] == "not collected by any job"]
    if uncollected:
        lines += ["", "## Test files no job collected", ""] + [f"- {r['file']} {r['test']}" for r in uncollected]
    if failing:
        lines += ["", "## Failures and errors", ""]
        for r in failing:
            where = ", ".join(f"{j}={r[f'outcome[{j}]']}" for j in jobs if r[f"outcome[{j}]"] in ("failed", "error"))
            lines.append(f"- `{r['file']}::{r['test']}` ({where}) {r['skip_or_failure_reason'][:300]}")
    text = "\n".join(lines) + "\n"
    if args.md:
        pathlib.Path(args.md).write_text(text, encoding="utf-8")
    print(text[:6000])

    if args.require_executed:
        bad = [r for r in never if r["never_executed_cause"] != "non-database"] + uncollected
        for r in bad[:200]:
            print(f"::error::executed by no job: {r['file']}::{r['test']} ({r['never_executed_cause']})")
        if bad:
            print(f"::error::{len(bad)} test(s)/file(s) are executed by no CI job")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

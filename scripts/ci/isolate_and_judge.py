#!/usr/bin/env python
"""Give every problem in a full-suite shard a clean second hearing, then judge.

A shard runs ~75 test files in ONE process against ONE database. A test can fail there
for a reason that is not the test's subject: rows another file committed, a module-level
cache or lock another file left behind, an account another file altered. Excluding such
a test would hide it; trusting the shard result alone would blame the wrong thing. So:

  1. PROBLEMS are collected from the shard's JUnit: every failure, every error, and
     every skip that scripts/ci/db_skip_guard.py classifies as database-reason or
     unclassified.
  2. Each FILE that has a problem is run again ALONE: a fresh Python process and a
     freshly created, freshly migrated database (never the shard's own).
  3. The verdict for each problem test is the isolated result:
       still fails / still skips for a bad reason  -> ::error, the job FAILS
       passes alone                                 -> ::warning "order- or
                                                      state-dependent", listed, not hidden
     A test that passed in the shard but FAILS alone on the clean database is also an
     ::error - the clean result is the one that counts.

Nothing is deselected, skipped or retried-until-green: the isolated run executes the
whole file exactly once and both results are uploaded.

Runs only against a loopback PostgreSQL service (refuses otherwise).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
# JUnit files are parsed with defusedxml (pinned in requirements.txt), not the
# standard-library parser.
from defusedxml.ElementTree import parse as _parse_xml
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db_skip_guard  # noqa: E402

LOOPBACK = {"127.0.0.1", "localhost", "::1"}
#: A parametrised id that embeds a uuid4 generated at import time differs in every
#: process; normalised so the shard's id and the isolated run's id are the same test.
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


_RANK = {"ok-skip": 0, "passed": 1, "bad-skip": 2, "failed": 3, "error": 3}


def outcomes(path: str) -> dict[str, tuple[str, str]]:
    """test id -> (passed | failed | error | bad-skip | ok-skip, one-line reason)."""
    out: dict[str, tuple[str, str]] = {}
    for case in _parse_xml(path).getroot().iter("testcase"):
        tid = _UUID.sub("<uuid>", db_skip_guard.test_id(case))
        state, reason = "passed", ""
        for tag in ("failure", "error"):
            el = case.find(tag)
            if el is not None:
                state = "failed" if tag == "failure" else "error"
                reason = " ".join((el.get("message") or "").split())[:300]
                break
        if state == "passed":
            for sk in case.findall("skipped"):
                if sk.get("type") == "pytest.xfail":
                    continue
                text = " ".join(" | ".join(x for x in [sk.get("message") or "", (sk.text or "").strip()] if x).split())
                kind = db_skip_guard.classify(text)[0]
                if kind != "non-database":
                    state, reason = "bad-skip", f"[{kind}] {text[:300]}"
                    break
                state, reason = "ok-skip", text[:300]
        # Two cases can normalise to one id: the worst result stands.
        if tid not in out or _RANK[state] > _RANK[out[tid][0]]:
            out[tid] = (state, reason)
    return out


def sh(cmd: list[str], env: dict | None = None) -> int:
    print("$ " + " ".join(cmd), flush=True)
    return subprocess.run(cmd, env=env).returncode


def fresh_database(name: str, base_url: str) -> str:
    """CREATE DATABASE name with the owner / app layout, migrate it to head; return its URL."""
    parsed = urlparse(base_url.replace("+asyncpg", ""))
    psql = ["psql", "-h", parsed.hostname, "-p", str(parsed.port or 5432), "-U", parsed.username,
            "-v", "ON_ERROR_STOP=1"]
    statements = [
        (["-d", "postgres"], f'DROP DATABASE IF EXISTS "{name}"'),
        (["-d", "postgres"], f'CREATE DATABASE "{name}" OWNER docuaction_owner'),
        (["-d", "postgres"], f"ALTER DATABASE \"{name}\" SET timezone = 'UTC'"),
        (["-d", name], "ALTER SCHEMA public OWNER TO docuaction_owner"),
        (["-d", name], "GRANT ALL ON SCHEMA public TO docuaction_owner"),
        (["-d", name], "GRANT USAGE, CREATE ON SCHEMA public TO docuaction_app"),
    ]
    for where, sql in statements:
        if sh([*psql, *where, "-q", "-c", sql]) != 0:
            raise SystemExit(f"::error::could not prepare the fresh database {name}")
    url = base_url.rsplit("/", 1)[0] + "/" + name
    if sh([sys.executable, "-m", "alembic", "upgrade", "head"], env=dict(os.environ, DATABASE_URL=url)) != 0:
        raise SystemExit(f"::error::alembic upgrade head failed on the fresh database {name}")
    return url


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("junit", nargs="+", help="the shard's JUnit file(s)")
    ap.add_argument("--out-prefix", default="db-isolated")
    ap.add_argument("--report", default="isolation-verdict.json")
    ap.add_argument("--pytest-args", default="")
    args = ap.parse_args(argv)

    base_url = os.environ["DATABASE_URL"]
    if urlparse(base_url.replace("+asyncpg", "")).hostname not in LOOPBACK:
        print("::error::refusing to run: DATABASE_URL is not a disposable loopback service")
        return 1

    shard: dict[str, tuple[str, str]] = {}
    for path in args.junit:
        shard.update(outcomes(path))
    problems = {t: v for t, v in shard.items() if v[0] in ("failed", "error", "bad-skip")}
    files = sorted({t.split("::", 1)[0] for t in problems})
    print(f"shard: {len(shard)} tests, {len(problems)} problem(s) in {len(files)} file(s)")
    for tid, (state, reason) in sorted(problems.items()):
        print(f"  shard {state}: {tid} -- {reason}")

    isolated: dict[str, tuple[str, str]] = {}
    for n, file in enumerate(files):
        stem = re.sub(r"\W+", "_", os.path.basename(file)[:-3])
        print(f"::group::isolated run {n + 1}/{len(files)}: {file}", flush=True)
        url = fresh_database(f"iso_{n}", base_url)
        junit = f"{args.out_prefix}-{stem}.xml"
        code = sh([sys.executable, "-m", "pytest", file, "-v", "--tb=short", "-rs", "-p", "no:cacheprovider",
                   f"--junitxml={junit}", *args.pytest_args.split()], env=dict(os.environ, DATABASE_URL=url))
        print("::endgroup::", flush=True)
        if code not in (0, 1) or not os.path.exists(junit):
            print(f"::error::isolated run of {file} did not complete (pytest exit {code})")
            for tid in problems:
                if tid.startswith(file + "::"):
                    isolated[tid] = ("error", f"isolated run did not complete (pytest exit {code})")
            continue
        isolated.update(outcomes(junit))

    errors, order_dependent = [], []
    for tid, (state, reason) in sorted(problems.items()):
        iso_state, iso_reason = isolated.get(tid, ("missing", "not reported by the isolated run"))
        if iso_state in ("passed", "ok-skip"):
            order_dependent.append({"test": tid, "shard": state, "shard_reason": reason, "isolated": iso_state})
        else:
            errors.append({"test": tid, "shard": state, "shard_reason": reason,
                           "isolated": iso_state, "isolated_reason": iso_reason})
    for tid, (iso_state, iso_reason) in sorted(isolated.items()):
        if tid not in problems and iso_state in ("failed", "error", "bad-skip"):
            errors.append({"test": tid, "shard": shard.get(tid, ("not run", ""))[0], "shard_reason": "",
                           "isolated": iso_state, "isolated_reason": iso_reason})

    for item in order_dependent:
        print(f"::warning::order- or state-dependent: {item['test']} -- {item['shard']} in the shard "
              f"({item['shard_reason'][:200]}), {item['isolated']} alone on a fresh database")
    for item in errors:
        print(f"::error::{item['test']} -- shard: {item['shard']}; alone on a fresh database: "
              f"{item['isolated']} -- {item['isolated_reason'][:300]}")
    with open(args.report, "w", encoding="utf-8") as fh:
        json.dump({"shard_tests": len(shard), "shard_problems": len(problems), "files_rerun": files,
                   "order_or_state_dependent": order_dependent, "errors": errors}, fh, indent=1)
    print(f"verdict: {len(errors)} real problem(s), {len(order_dependent)} order- or state-dependent, "
          f"{len(files)} file(s) rerun alone")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

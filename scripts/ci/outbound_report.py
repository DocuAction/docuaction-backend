#!/usr/bin/env python
"""Print what scripts/ci/pytest_outbound_recorder.py recorded for one job.

Always prints the one line a reader needs: how many attempts were made to a PROJECT
host (refused, kind BLOCKED). Exit code: 1 if there is any BLOCKED line - a test or the
server tried to reach one of the project's own deployed environments, and the recorder
refused it - otherwise 0. A missing or empty record file is 0.
"""
from __future__ import annotations

import collections
import os
import sys


def main(argv: list[str]) -> int:
    path = argv[1] if len(argv) > 1 else os.environ.get("OUTBOUND_RECORD_FILE", "outbound-attempts.tsv")
    rows = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            rows = [line.rstrip("\n").split("\t") for line in fh if line.count("\t") >= 3]
    blocked = [r for r in rows if r[1] == "BLOCKED"]
    refused_all = [r for r in rows if r[1] == "REFUSED"]
    names = collections.Counter(r[2].strip("b'") for r in rows if r[1] == "resolve")
    connects = sum(1 for r in rows if r[1] == "connect")
    service = sum(1 for r in rows if r[1] == "service")
    literal = sum(1 for r in rows if r[1] == "literal")
    datagrams = sum(1 for r in rows if r[1] == "sendto")
    print(f"OUTBOUND SUMMARY file={path} project_host_attempts_refused={len(blocked)} "
          f"other_names_resolved={sum(names.values())} connects={connects} "
          f"test_files={len({r[0].split('::')[0] for r in rows})} "
          f"non_loopback_refused={len(refused_all)} "
          f"own_service_container_connects={service} literal_ip_parses={literal} "
          f"datagram_sends={datagrams}")
    for r in refused_all:
        print(f"  REFUSED {r[2]}:{r[3]} in {r[0]}")
    for r in blocked:
        print(f"::warning::refused project host {r[2]}:{r[3]} in {r[0]}")
    for name, n in names.most_common(40):
        print(f"  resolve {n:4d}  {name}")
    if blocked:
        print(f"::error::{len(blocked)} attempt(s) to reach a project environment host were refused; "
              "a CI job must not try to reach a deployed environment")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

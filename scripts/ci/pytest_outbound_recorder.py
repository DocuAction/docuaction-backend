"""pytest plugin: RECORD every attempt to reach a non-loopback address; REFUSE the
project's own deployed environments.

Loaded by every CI job that runs tests (`-p pytest_outbound_recorder`, or PYTEST_ADDOPTS,
with scripts/ci on PYTHONPATH), and imported by scripts/ci/uvicorn_recorded.py so the
live server process the journey job starts is measured too (the module needs only the
standard library; the two pytest hooks at the bottom are inert outside pytest).
Once the whole suite runs against a real database, code paths that used to
be skipped execute, and some of them may call a third-party service (NPPES, OIG, SAM,
USPS, news feeds) from the CI runner. This plugin answers "did any test try?" with
evidence rather than by reading logs: it wraps socket.getaddrinfo and
socket.socket.connect / connect_ex, and appends one line per attempt whose target is
not loopback to OUTBOUND_RECORD_FILE:

    <test node id> \t <kind> \t <host> \t <port>

It never changes the result of a call it merely observes. ONE class of target is
refused outright (name resolution fails with socket.gaierror, recorded as "BLOCKED"):
host names under OUTBOUND_BLOCK_SUFFIXES - the project's own deployed environments. A CI
test job must never reach DEV or Production, whatever a default in application code
says: run 47615120308 recorded tests/test_rbac_roles.py::test_qalead_can_access_qa_endpoints
resolving and connecting to api-prod.docuaction.io:443 through the QA readiness probe,
whose base URL defaulted to Production when QA_BASE_URL was unset.

Second mode, DEFAULT OFF: OUTBOUND_REFUSE_NON_LOOPBACK=1 refuses EVERY non-loopback
target - name resolution raises socket.gaierror and a connect to a non-loopback address
raises ConnectionRefusedError - recorded as "REFUSED". It is for the day the tests that
still call the public federal sources (NPPES, OIG, SAM) run from fixtures instead; until
then turning it on would fail those tests, so no workflow sets it.

OUTBOUND_RECORD_LABEL names the process in the first column when no test is running
(the live server uses "(uvicorn server process)").
"""
from __future__ import annotations

import ipaddress
import os
import socket

_PATH = os.environ.get("OUTBOUND_RECORD_FILE", "outbound-attempts.tsv")
_LOCAL_NAMES = {"localhost", "postgres", "testserver", "test", ""}
_BLOCK_SUFFIXES = tuple(s.strip().lower() for s in os.environ.get(
    "OUTBOUND_BLOCK_SUFFIXES",
    "docuaction.io,azurewebsites.net,database.azure.com,azurecontainerapps.io,azurestaticapps.net",
).split(",") if s.strip())


def _blocked(host) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    name = str(host or "").lower().rstrip(".")
    return any(name == s or name.endswith("." + s) for s in _BLOCK_SUFFIXES)


_REFUSE_ALL = os.environ.get("OUTBOUND_REFUSE_NON_LOOPBACK", "").strip().lower() in ("1", "true", "yes", "on")
_current = {"nodeid": os.environ.get("OUTBOUND_RECORD_LABEL", "(outside a test)")}
_seen: set = set()


def _is_local(host) -> bool:
    if host is None:
        return True
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    host = str(host)
    if host.lower() in _LOCAL_NAMES or host == socket.gethostname():
        return True
    try:
        ip = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return False
    return ip.is_loopback or ip.is_unspecified or ip.is_link_local


def _record(kind: str, host, port) -> None:
    try:
        if _is_local(host):
            return
        key = (_current["nodeid"], kind, str(host), str(port))
        if key in _seen:
            return
        _seen.add(key)
        with open(_PATH, "a", encoding="utf-8") as fh:
            fh.write("\t".join(key) + "\n")
    except Exception:  # noqa: BLE001 - an observer must never break the observed call
        pass


_real_getaddrinfo = socket.getaddrinfo
_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex


def _getaddrinfo(host, port, *args, **kwargs):
    if _blocked(host):
        _record("BLOCKED", host, port)
        raise socket.gaierror(socket.EAI_NONAME, "refused by pytest_outbound_recorder: project environment host")
    if _REFUSE_ALL and not _is_local(host):
        _record("REFUSED", host, port)
        raise socket.gaierror(socket.EAI_NONAME, "refused by pytest_outbound_recorder: non-loopback name (OUTBOUND_REFUSE_NON_LOOPBACK)")
    _record("resolve", host, port)
    return _real_getaddrinfo(host, port, *args, **kwargs)


def _refuse_connect(address) -> None:
    if _REFUSE_ALL and not _is_local(address[0]):
        _record("REFUSED", address[0], address[1])
        raise ConnectionRefusedError("refused by pytest_outbound_recorder: non-loopback address (OUTBOUND_REFUSE_NON_LOOPBACK)")


def _connect(self, address, *args, **kwargs):
    if isinstance(address, tuple) and len(address) >= 2:
        _refuse_connect(address)
        _record("connect", address[0], address[1])
    return _real_connect(self, address, *args, **kwargs)


def _connect_ex(self, address, *args, **kwargs):
    if isinstance(address, tuple) and len(address) >= 2:
        _refuse_connect(address)
        _record("connect", address[0], address[1])
    return _real_connect_ex(self, address, *args, **kwargs)


socket.getaddrinfo = _getaddrinfo
socket.socket.connect = _connect
socket.socket.connect_ex = _connect_ex


def pytest_runtest_logstart(nodeid, location):
    _current["nodeid"] = nodeid


def pytest_runtest_logfinish(nodeid, location):
    _current["nodeid"] = "(between tests, after %s)" % nodeid

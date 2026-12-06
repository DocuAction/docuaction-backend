"""pytest plugin: RECORD every attempt to reach a non-loopback address. Blocks nothing.

Loaded only by the db-full-suite job (`-p pytest_outbound_recorder` with scripts/ci on
PYTHONPATH). Once the whole suite runs against a real database, code paths that used to
be skipped execute, and some of them may call a third-party service (NPPES, OIG, SAM,
USPS, news feeds) from the CI runner. This plugin answers "did any test try?" with
evidence rather than by reading logs: it wraps socket.getaddrinfo and
socket.socket.connect / connect_ex, and appends one line per attempt whose target is
not loopback to OUTBOUND_RECORD_FILE:

    <test node id> \t <kind> \t <host> \t <port>

It never raises and never changes the result of the call it observes.
"""
from __future__ import annotations

import ipaddress
import os
import socket

_PATH = os.environ.get("OUTBOUND_RECORD_FILE", "outbound-attempts.tsv")
_LOCAL_NAMES = {"localhost", "postgres", "testserver", "test", ""}
_current = {"nodeid": "(outside a test)"}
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
    _record("resolve", host, port)
    return _real_getaddrinfo(host, port, *args, **kwargs)


def _connect(self, address, *args, **kwargs):
    if isinstance(address, tuple) and len(address) >= 2:
        _record("connect", address[0], address[1])
    return _real_connect(self, address, *args, **kwargs)


def _connect_ex(self, address, *args, **kwargs):
    if isinstance(address, tuple) and len(address) >= 2:
        _record("connect", address[0], address[1])
    return _real_connect_ex(self, address, *args, **kwargs)


socket.getaddrinfo = _getaddrinfo
socket.socket.connect = _connect
socket.socket.connect_ex = _connect_ex


def pytest_runtest_logstart(nodeid, location):
    _current["nodeid"] = nodeid


def pytest_runtest_logfinish(nodeid, location):
    _current["nodeid"] = "(between tests, after %s)" % nodeid

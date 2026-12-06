"""pytest plugin: RECORD every attempt to reach a non-loopback address; REFUSE the
project's own deployed environments.

Loaded by every CI job that runs tests (`-p pytest_outbound_recorder`, or PYTEST_ADDOPTS,
with scripts/ci on PYTHONPATH), and imported by scripts/ci/uvicorn_recorded.py so the
live server process the journey job starts is measured too (the module needs only the
standard library; the two pytest hooks at the bottom are inert outside pytest).
Once the whole suite runs against a real database, code paths that used to
be skipped execute, and some of them may call a third-party service (NPPES, OIG, SAM,
USPS, news feeds) from the CI runner. This plugin answers "did any test try?" with
evidence rather than by reading logs: it wraps socket.getaddrinfo,
socket.gethostbyname / gethostbyname_ex, socket.socket.connect / connect_ex and
socket.socket.sendto (datagrams, which need no connect), and appends one line per
attempt whose target is not loopback to OUTBOUND_RECORD_FILE:

    <test node id> \t <kind> \t <host> \t <port>

It never changes the result of a call it merely observes. ONE class of target is
refused outright (name resolution fails with socket.gaierror, recorded as "BLOCKED"):
host names under OUTBOUND_BLOCK_SUFFIXES - the project's own deployed environments. A CI
test job must never reach DEV or Production, whatever a default in application code
says: run 47615120308 recorded tests/test_rbac_roles.py::test_qalead_can_access_qa_endpoints
resolving and connecting to api-prod.docuaction.io:443 through the QA readiness probe,
whose base URL defaulted to Production when QA_BASE_URL was unset.

Second mode: OUTBOUND_REFUSE_NON_LOOPBACK=1 refuses EVERY non-loopback target - DNS name
resolution raises socket.gaierror and a connect to a non-loopback address raises
ConnectionRefusedError - recorded as "REFUSED". One thing is let through: getaddrinfo on
a LITERAL IP address (recorded as "literal"), which is parsing and sends nothing; a
connect to that address is still refused. The CI workflows set it to 1.

OUTBOUND_RECORD_LABEL names the process in the first column when no test is running
(the live server uses "(uvicorn server process)").

NOT SEEN by this plugin, because they do not pass through the Python socket module:
clients that resolve or connect in C code (libpq, uvloop, gRPC core), child processes,
socket.sendmsg, and the Windows proactor event loop's datagram path. Absence of a line
is therefore not proof that nothing was attempted by those routes.
"""
from __future__ import annotations

import ipaddress
import os
import socket

_PATH = os.environ.get("OUTBOUND_RECORD_FILE", "outbound-attempts.tsv")
_LOCAL_NAMES = {"localhost", "testserver", "test", ""}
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
    # Link-local is NOT local: 169.254.169.254 is the cloud metadata endpoint.
    return ip.is_loopback or ip.is_unspecified


# Names of this job's own service containers (GitHub Actions `services:` keys reached by
# name from a job container). Only an address one of these names resolved to is treated
# as the job itself; nothing is exempted by address range.
# Empty by default. Format: "name:port[,name:port]", e.g. "postgres:5432"; set only in a
# job that runs in a container beside its service. A connect is allowed only to a
# PRIVATE address that name resolved to, and only on that port.
_SERVICES = {}
for _item in os.environ.get("OUTBOUND_SERVICE_NAMES", "").split(","):
    _name, _sep, _port = _item.strip().lower().rpartition(":")
    if _sep and _name and _port.isdigit():
        _SERVICES[_name] = int(_port)
_service_addrs: set = set()   # (ip, port)


def _is_service_name(host) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    return str(host or "").lower() in _SERVICES


def _is_service_addr(address) -> bool:
    try:
        return (str(address[0]), int(address[1])) in _service_addrs
    except Exception:  # noqa: BLE001
        return False


def _is_ip_literal(host) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    try:
        ipaddress.ip_address(str(host).split("%")[0])
    except ValueError:
        return False
    return True


def _record(kind: str, host, port) -> None:
    try:
        if _is_local(host):
            return
        if kind == "connect" and _is_service_addr((host, port)):
            kind = "service"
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
_real_gethostbyname = socket.gethostbyname
_real_gethostbyname_ex = socket.gethostbyname_ex
_real_sendto = socket.socket.sendto


def _getaddrinfo(host, port, *args, **kwargs):
    if _blocked(host):
        _record("BLOCKED", host, port)
        raise socket.gaierror(socket.EAI_NONAME, "refused by pytest_outbound_recorder: project environment host")
    if _REFUSE_ALL and not _is_local(host) and not _is_service_name(host):
        if _is_ip_literal(host):
            # "Resolving" a literal address is pure parsing: no DNS query, no packet.
            # Let it through so application code that validates an address (and
            # refuses it with its own error) is what answers. Any CONNECT to that
            # address is still refused below.
            _record("literal", host, port)
            return _real_getaddrinfo(host, port, *args, **kwargs)
        _record("REFUSED", host, port)
        raise socket.gaierror(socket.EAI_NONAME, "refused by pytest_outbound_recorder: non-loopback name (OUTBOUND_REFUSE_NON_LOOPBACK)")
    _record("resolve", host, port)
    result = _real_getaddrinfo(host, port, *args, **kwargs)
    if _is_service_name(host):
        # The job's own service container (the disposable database) answers on a
        # private bridge address, not loopback. Remember what its name resolved to
        # so a connect to exactly that address is the job talking to itself.
        want = _SERVICES[(host.decode("ascii", "replace") if isinstance(host, bytes) else str(host)).lower()]
        for item in result:
            try:
                ip = str(item[4][0])
                if ipaddress.ip_address(ip.split("%")[0]).is_private:
                    _service_addrs.add((ip, want))
            except Exception:  # noqa: BLE001
                pass
    return result


def _refuse_connect(address) -> None:
    if _blocked(address[0]):
        _record("BLOCKED", address[0], address[1])
        raise ConnectionRefusedError("refused by pytest_outbound_recorder: project environment host")
    if _is_service_addr(address):
        return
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


def _check_name_lookup(host) -> None:
    """The getaddrinfo decision, for the older name-lookup calls: refuse a project
    host always, refuse any other non-loopback NAME when refusal is on, let a literal
    address through (parsing only), and record what was asked."""
    if _blocked(host):
        _record("BLOCKED", host, "")
        raise socket.gaierror(socket.EAI_NONAME, "refused by pytest_outbound_recorder: project environment host")
    if _REFUSE_ALL and not _is_local(host) and not _is_service_name(host):
        if _is_ip_literal(host):
            _record("literal", host, "")
            return
        _record("REFUSED", host, "")
        raise socket.gaierror(socket.EAI_NONAME, "refused by pytest_outbound_recorder: non-loopback name (OUTBOUND_REFUSE_NON_LOOPBACK)")
    _record("resolve", host, "")


def _gethostbyname(hostname):
    _check_name_lookup(hostname)
    return _real_gethostbyname(hostname)


def _gethostbyname_ex(hostname):
    _check_name_lookup(hostname)
    return _real_gethostbyname_ex(hostname)


def _sendto(self, data, *args):
    # sendto(data, address) or sendto(data, flags, address): the address is last.
    address = args[-1] if args else None
    if isinstance(address, tuple) and len(address) >= 2:
        _refuse_connect(address)
        _record("sendto", address[0], address[1])
    return _real_sendto(self, data, *args)


socket.getaddrinfo = _getaddrinfo
socket.gethostbyname = _gethostbyname
socket.gethostbyname_ex = _gethostbyname_ex
socket.socket.connect = _connect
socket.socket.connect_ex = _connect_ex
socket.socket.sendto = _sendto


def pytest_runtest_logstart(nodeid, location):
    _current["nodeid"] = nodeid


def pytest_runtest_logfinish(nodeid, location):
    _current["nodeid"] = "(between tests, after %s)" % nodeid

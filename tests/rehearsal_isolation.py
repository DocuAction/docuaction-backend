"""Isolation and pass/fail rules of the migration rehearsal. No database, no environment needed to import."""
import collections
import ipaddress
import os
import re

LOOPBACK = ("127.0.0.1", "localhost", "::1")
#: A name that must never be a destination of a rehearsal, whatever else is allowed.
FORBIDDEN_HOST = re.compile(r"docuaction[\w-]*\.|azurewebsites|\.azure\.com|\.azure-api\.|windows\.net", re.I)

#: Imported automatically by the application process (it is first on PYTHONPATH): nothing but loopback is
#: reachable, and every other attempt is written down.
_GUARD = '''import ipaddress
import os
import socket

_LOG = os.environ["REHEARSAL_EGRESS_LOG"]


def _check(host):
    name = host.decode() if isinstance(host, bytes) else host
    if name in (None, "", "localhost"):
        return
    try:
        address = ipaddress.ip_address(str(name))
    except ValueError:
        address = None          # a name, however it is spelled, is never resolved
    if address is not None and (address.is_loopback or address.is_unspecified):
        return
    with open(_LOG, "a") as log:
        log.write(str(name) + "\\n")
    raise OSError("rehearsal: outbound connection refused")


def _wrap_name(original):
    def wrapped(host, *args, **kwargs):
        _check(host)
        return original(host, *args, **kwargs)
    return wrapped


def _wrap_connect(original):
    def wrapped(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            _check(address[0])
        return original(self, address)
    return wrapped


socket.getaddrinfo = _wrap_name(socket.getaddrinfo)
socket.gethostbyname = _wrap_name(socket.gethostbyname)
socket.socket.connect = _wrap_connect(socket.socket.connect)
socket.socket.connect_ex = _wrap_connect(socket.socket.connect_ex)
'''


def host_of(url):
    found = re.match(r"^[a-z0-9+]+://(?:[^/@]*@)?(\[[^\]]+\]|[^/:?#]+)", url or "", re.I)
    return found.group(1).strip("[]") if found else None


def assert_isolated(env):
    """Every destination the application is given is this machine; no setting names a deployed system."""
    for key, value in env.items():
        if key in ("PATH", "HOME", "PYTHONPATH", "REHEARSAL_EGRESS_LOG"):
            continue
        if FORBIDDEN_HOST.search(value):
            raise SystemExit(f"REFUSED (rehearsal isolation): {key} names a deployed system.")
        host = host_of(value)
        if host is not None and host not in LOOPBACK:
            raise SystemExit(f"REFUSED (rehearsal isolation): {key} points off this machine.")


def application_env(database_url, app_dir, guard_dir, port):
    """The whole environment of the application process: nothing is inherited beyond PATH, HOME and LANG."""
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG")}
    local = f"http://127.0.0.1:{port}"
    os.makedirs(guard_dir, exist_ok=True)
    with open(os.path.join(guard_dir, "sitecustomize.py"), "w", encoding="utf-8") as guard:
        guard.write(_GUARD)
    env.update(DATABASE_URL=database_url.replace("postgresql://", "postgresql+asyncpg://"),
               SECRET_KEY="rehearsal-only-" + "k7Qz" * 16, ALLOWED_HOSTS="*", ENVIRONMENT="production",
               STARTUP_SCHEMA_MUTATION_ENABLED="false", QA_BASE_URL=local, API_PUBLIC_URL=local,
               BULLETIN_PUBLIC_BASE_URL=local, FRONTEND_URL=local,
               PYTHONPATH=os.pathsep.join([guard_dir, app_dir]),
               REHEARSAL_EGRESS_LOG=os.path.join(guard_dir, "egress.log"))
    assert_isolated(env)
    return env


def check_egress(path):
    """Returns the blocked destinations; an attempt to reach a deployed system fails the rehearsal."""
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as log:
        hosts = sorted(set(log.read().split()))
    named = [h for h in hosts if FORBIDDEN_HOST.search(h)]
    if named:
        raise SystemExit(f"REHEARSAL: the application tried to reach a deployed system: {named}")
    return hosts


_MARKERS = re.compile(
    r"(permission denied[^\"\\]*|must be owner[^\"\\]*|UndefinedColumn\w*|UndefinedTable\w*|NotNullViolation\w*|"
    r"(?:relation|column|function) [^\"\\]*? does not exist|(?:relation|column|function) \"[^\"]+\" does not exist)")


def diagnostics(log_text):
    """{identity: occurrences} of the schema and permission diagnostics in an application log."""
    found = collections.Counter()
    for line in log_text.splitlines():
        for match in _MARKERS.findall(line):
            # only generated identifiers are folded; digits are part of table, column and function names
            found[re.sub(r"[0-9a-f]{8}-[0-9a-f-]{27}", "N", match.strip())] += 1
    return found


def new_diagnostics(baseline, run):
    """What a run has that the baseline did not, by identity and by number of occurrences."""
    return dict(collections.Counter(run) - collections.Counter(baseline))


def _failed(status):
    return status == "timeout" or (isinstance(status, int) and status >= 500)


def current_failures(baseline, current):
    """Requests of the current application that fail the run: the signed-in user check, or any server error or
    timeout that the previous application did not also give on the same request (new requests included)."""
    failures = {k: (baseline.get(k), v) for k, v in current.items() if _failed(v) and not _failed(baseline.get(k))}
    if current.get("GET me") != 200:
        failures["GET me"] = (baseline.get("GET me"), current.get("GET me"))
    return failures


def require_loopback_url(url, name="CONV_SUPERUSER_URL"):
    """The superuser connection drops databases and roles: it may only ever name this machine."""
    host = host_of(url)
    try:
        local = host == "localhost" or ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        local = False
    # libpq also takes the destination from the query string; none of that is accepted here
    redirected = re.search(r"[?&](host|hostaddr|service|servicefile)=", url or "", re.I)
    if not local or redirected or FORBIDDEN_HOST.search(url or ""):
        raise SystemExit(f"REFUSED (rehearsal isolation): {name} must name a loopback address; got host {host!r}. "
                         f"Nothing was dropped or created.")


def missing_requests(baseline, run, declared_skips=()):
    """Baseline requests a later run did not make, other than the ones it declared it would skip. A request that
    silently disappears would otherwise never be compared."""
    declared = set(declared_skips) | {"POST signup"}
    return sorted(k for k in baseline if k not in run and k not in declared)


def require_write(status, rows, label):
    """The write probe has to succeed and be visible; anything else, including a skip, fails the rehearsal."""
    if status not in (200, 201) or rows != 1:
        raise SystemExit(f"REHEARSAL: recipient write probe failed [{label}]: status={status}, rows={rows}")

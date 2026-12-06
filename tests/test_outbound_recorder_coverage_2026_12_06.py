"""The CI outbound recorder sees name lookups and datagrams, and the report
fails a job that tried to reach a project environment.

Each case runs the recorder in its own Python process with its own record
file, so nothing here is written to the record file of the job running these
tests. No case sends anything off the machine: a refused call never reaches
the network, and the one "observed" datagram case replaces the real send.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pytestmark = pytest.mark.regression

CI_DIR = Path(__file__).resolve().parents[1] / "scripts" / "ci"
REPORT = CI_DIR / "outbound_report.py"

# 192.0.2.0/24 is reserved for documentation (RFC 5737) and is never routed.
UNROUTED = "192.0.2.1"


def _run(code, record, *, refuse=True, extra_env=None):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("OUTBOUND_") and k not in ("PYTEST_ADDOPTS", "PYTHONPATH")}
    env["PYTHONPATH"] = str(CI_DIR)
    env["OUTBOUND_RECORD_FILE"] = str(record)
    env["OUTBOUND_RECORD_LABEL"] = "(recorder test)"
    if refuse:
        env["OUTBOUND_REFUSE_NON_LOOPBACK"] = "1"
    env.update(extra_env or {})
    done = subprocess.run([sys.executable, "-c", "import pytest_outbound_recorder as rec, socket\n"
                           + textwrap.dedent(code)],
                          env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr[-2000:]
    return done.stdout


def _lines(record):
    if not Path(record).exists():
        return []
    return [line.split("\t") for line in Path(record).read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("call", ["gethostbyname", "gethostbyname_ex"])
def test_a_name_lookup_off_the_machine_is_refused_and_recorded(tmp_path, call):
    record = tmp_path / "record.tsv"
    out = _run(f"""
        try:
            socket.{call}("recorder-lookup-test.invalid")
        except socket.gaierror as exc:
            print("REFUSED-BY-RECORDER" if "pytest_outbound_recorder" in str(exc) else "OTHER", flush=True)
        else:
            print("NOT-REFUSED", flush=True)
    """, record)
    assert out.strip() == "REFUSED-BY-RECORDER"
    assert [(r[1], r[2]) for r in _lines(record)] == [("REFUSED", "recorder-lookup-test.invalid")]


@pytest.mark.parametrize("call", ["gethostbyname", "gethostbyname_ex"])
@pytest.mark.parametrize("refuse", [True, False])
def test_a_project_host_lookup_is_blocked_in_both_modes(tmp_path, call, refuse):
    record = tmp_path / "record.tsv"
    out = _run(f"""
        try:
            socket.{call}("api-something.docuaction.io")
        except socket.gaierror as exc:
            print("REFUSED-BY-RECORDER" if "pytest_outbound_recorder" in str(exc) else "OTHER", flush=True)
        else:
            print("NOT-REFUSED", flush=True)
    """, record, refuse=refuse)
    assert out.strip() == "REFUSED-BY-RECORDER"
    assert [(r[1], r[2]) for r in _lines(record)] == [("BLOCKED", "api-something.docuaction.io")]


def test_loopback_lookups_still_work_and_leave_no_line(tmp_path):
    record = tmp_path / "record.tsv"
    out = _run("""
        print(socket.gethostbyname("127.0.0.1"), socket.gethostbyname_ex("127.0.0.1")[2], flush=True)
        print(socket.gethostbyname("localhost").startswith("127."), flush=True)
    """, record)
    assert out.splitlines() == ["127.0.0.1 ['127.0.0.1']", "True"]
    assert _lines(record) == []


def test_a_literal_address_lookup_is_parsing_only(tmp_path):
    record = tmp_path / "record.tsv"
    out = _run(f"""
        print(socket.gethostbyname("{UNROUTED}"), flush=True)
    """, record)
    assert out.strip() == UNROUTED
    assert [(r[1], r[2]) for r in _lines(record)] == [("literal", UNROUTED)]


@pytest.mark.parametrize("arguments", ['b"x", ("{ip}", 9)', 'b"x", 0, ("{ip}", 9)'],
                         ids=["data-address", "data-flags-address"])
def test_a_datagram_off_the_machine_is_refused_and_recorded(tmp_path, arguments):
    record = tmp_path / "record.tsv"
    out = _run(f"""
        def _must_not_run(*a, **k):
            raise SystemExit("the real send was reached")
        rec._real_sendto = _must_not_run
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.sendto({arguments.format(ip=UNROUTED)})
        except ConnectionRefusedError as exc:
            print("REFUSED-BY-RECORDER" if "pytest_outbound_recorder" in str(exc) else "OTHER", flush=True)
        else:
            print("NOT-REFUSED", flush=True)
        finally:
            s.close()
    """, record)
    assert out.strip() == "REFUSED-BY-RECORDER"
    assert [(r[1], r[2], r[3]) for r in _lines(record)] == [("REFUSED", UNROUTED, "9")]


def test_a_datagram_is_recorded_when_refusal_is_off(tmp_path):
    record = tmp_path / "record.tsv"
    out = _run(f"""
        sent = []
        rec._real_sendto = lambda self, data, *args: sent.append(args[-1]) or len(data)
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        print(s.sendto(b"abc", ("{UNROUTED}", 9)), sent, flush=True)
        s.close()
    """, record, refuse=False)
    assert out.strip() == f"3 [('{UNROUTED}', 9)]"
    assert [(r[1], r[2], r[3]) for r in _lines(record)] == [("sendto", UNROUTED, "9")]


def test_a_loopback_datagram_is_delivered_and_leaves_no_line(tmp_path):
    record = tmp_path / "record.tsv"
    out = _run("""
        receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receiver.bind(("127.0.0.1", 0))
        receiver.settimeout(10)
        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sender.sendto(b"loopback-datagram", receiver.getsockname())
        print(receiver.recvfrom(64)[0].decode(), flush=True)
        sender.close(); receiver.close()
    """, record)
    assert out.strip() == "loopback-datagram"
    assert _lines(record) == []


def test_connect_and_getaddrinfo_are_still_refused(tmp_path):
    record = tmp_path / "record.tsv"
    out = _run(f"""
        try:
            socket.getaddrinfo("recorder-lookup-test.invalid", 443)
        except socket.gaierror:
            print("lookup-refused", flush=True)
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.connect(("{UNROUTED}", 443))
        except ConnectionRefusedError:
            print("connect-refused", flush=True)
        finally:
            s.close()
    """, record)
    assert out.splitlines() == ["lookup-refused", "connect-refused"]
    assert [r[1] for r in _lines(record)] == ["REFUSED", "REFUSED"]


# ── the report ───────────────────────────────────────────────────────────────

def _report(record):
    return subprocess.run([sys.executable, str(REPORT), str(record)],
                          capture_output=True, text=True, timeout=60)


def _write(record, rows):
    Path(record).write_text("".join("\t".join(r) + "\n" for r in rows), encoding="utf-8")


def test_the_report_passes_when_there_is_no_record_file(tmp_path):
    done = _report(tmp_path / "absent.tsv")
    assert done.returncode == 0
    assert "project_host_attempts_refused=0" in done.stdout


def test_the_report_passes_on_refused_and_observed_lines(tmp_path):
    record = tmp_path / "record.tsv"
    _write(record, [
        ["tests/test_a.py::test_one", "REFUSED", "example.invalid", "443"],
        ["tests/test_a.py::test_one", "literal", UNROUTED, "443"],
        ["tests/test_b.py::test_two", "sendto", UNROUTED, "9"],
        ["tests/test_b.py::test_two", "service", "172.18.0.2", "5432"],
    ])
    done = _report(record)
    assert done.returncode == 0
    assert "non_loopback_refused=1" in done.stdout
    assert "datagram_sends=1" in done.stdout


def test_the_report_fails_on_any_project_host_attempt(tmp_path):
    record = tmp_path / "record.tsv"
    _write(record, [
        ["tests/test_a.py::test_one", "REFUSED", "example.invalid", "443"],
        ["tests/test_c.py::test_three", "BLOCKED", "api-something.docuaction.io", "443"],
    ])
    done = _report(record)
    assert done.returncode == 1
    assert "project_host_attempts_refused=1" in done.stdout
    assert "tests/test_c.py::test_three" in done.stdout
    assert "::error::" in done.stdout


def test_a_record_made_by_the_recorder_fails_the_report(tmp_path):
    record = tmp_path / "record.tsv"
    _run("""
        try:
            socket.gethostbyname("api-something.docuaction.io")
        except socket.gaierror:
            pass
    """, record)
    assert _report(record).returncode == 1

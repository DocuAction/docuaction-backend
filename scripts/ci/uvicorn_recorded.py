#!/usr/bin/env python
"""Start uvicorn with the outbound recorder installed in the SERVER process.

Test-harness only. The journey job talks to a real uvicorn server over HTTP; that server
is a separate process, so the pytest plugin in the test process cannot see what the
application itself tries to reach. This launcher imports the recorder first (which wraps
socket.getaddrinfo / connect and refuses project hosts), then hands over to uvicorn with
the same command-line arguments:

    python scripts/ci/uvicorn_recorded.py app.main:app --host 127.0.0.1 --port 8103

Set OUTBOUND_RECORD_FILE (and optionally OUTBOUND_RECORD_LABEL) for the server process so
its attempts land in their own file. Application code is not changed by this.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.getcwd())

import pytest_outbound_recorder  # noqa: E402,F401  (import installs the wrappers)
import uvicorn.main  # noqa: E402


def _positive_control() -> None:
    """With refusal on, prove THIS process refuses through the asyncio path the server uses.

    Resolves a name under the reserved .invalid TLD through an asyncio event loop; the
    recorder must refuse it (no DNS query is sent) and write a REFUSED line to the
    record file. If it is not refused, the server is not started.
    """
    import asyncio
    import socket

    async def _try():
        loop = asyncio.get_running_loop()
        await loop.getaddrinfo("recorder-positive-control.invalid", 443)

    try:
        asyncio.run(_try())
    except socket.gaierror as exc:
        if "pytest_outbound_recorder" in str(exc):
            print("outbound recorder positive control: refused as expected", flush=True)
            return
    sys.exit("outbound recorder positive control FAILED: a non-loopback name was not refused")


if __name__ == "__main__":
    # uvloop resolves and connects in C, below the Python socket module the recorder
    # wraps; uvicorn[standard] would pick it automatically. Force the asyncio loop so
    # the server process is actually measured.
    if "--loop" not in sys.argv:
        sys.argv += ["--loop", "asyncio"]
    if pytest_outbound_recorder._REFUSE_ALL:
        _positive_control()
    sys.exit(uvicorn.main.main())

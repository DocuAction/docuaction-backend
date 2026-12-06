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

if __name__ == "__main__":
    sys.exit(uvicorn.main.main())

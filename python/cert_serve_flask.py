"""Serves ``cert_app_flask`` with werkzeug — the WSGI counterpart of uvicorn.

The adapter mounts on ``app.wsgi_app``, so any WSGI server works; werkzeug's is
already a dependency of Flask and keeps the harness free of new packages.
"""

import os
import signal
import sys

from werkzeug.serving import run_simple

from cert_app_flask import app

# A background job inherits SIGINT=SIG_IGN from the shell, so the certification
# script stops the server with SIGTERM. Turn it into a normal interpreter exit so
# the adapter's atexit §9.2 descriptor removal runs.
signal.signal(signal.SIGTERM, lambda _signum, _frame: sys.exit(0))

PORT = int(os.environ.get("TOKENSAFE_CERT_PORT") or "18093")
run_simple("127.0.0.1", PORT, app, threaded=True, use_reloader=False, use_debugger=False)

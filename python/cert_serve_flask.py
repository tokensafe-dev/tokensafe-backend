"""Serves ``cert_app_flask`` with werkzeug — the WSGI counterpart of uvicorn.

The adapter mounts on ``app.wsgi_app``, so any WSGI server works; werkzeug's is
already a dependency of Flask and keeps the harness free of new packages.
"""

import os

from werkzeug.serving import run_simple

from cert_app_flask import app

PORT = int(os.environ.get("TOKENSAFE_CERT_PORT") or "18093")
run_simple("127.0.0.1", PORT, app, threaded=True, use_reloader=False, use_debugger=False)

"""Serves ``cert_app_django`` with werkzeug (WSGI, no runserver needed)."""

import os
import signal
import sys

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "cert_app_django_settings")

from werkzeug.serving import run_simple

from cert_app_django import application

# See cert_serve_flask: the script stops the server with SIGTERM, which must be a
# normal exit so the adapter's atexit descriptor removal runs.
signal.signal(signal.SIGTERM, lambda _signum, _frame: sys.exit(0))

PORT = int(os.environ.get("TOKENSAFE_CERT_PORT") or "18094")
run_simple("127.0.0.1", PORT, application, threaded=True, use_reloader=False, use_debugger=False)

"""Serves ``cert_app_django`` with werkzeug (WSGI, no runserver needed)."""

import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "cert_app_django_settings")

from werkzeug.serving import run_simple

from cert_app_django import application

PORT = int(os.environ.get("TOKENSAFE_CERT_PORT") or "18094")
run_simple("127.0.0.1", PORT, application, threaded=True, use_reloader=False, use_debugger=False)

"""Live Django WSGI application for python/certify-django.sh.

A real Django project (``cert_app_django_settings`` + ``cert_app_django_urls``)
with one engine the certificate can read: the SQLAlchemy engine is passed to
``mount_tokensafe`` explicitly, because Django's own DB layer is not SQLAlchemy
and the adapter never guesses at a connection it does not own.
"""

import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "cert_app_django_settings")

import django  # noqa: E402

django.setup()

from django.core.wsgi import get_wsgi_application  # noqa: E402

from cert_app_django_engine import engine  # noqa: E402
from tokensafe_python.adapters.django import mount_tokensafe  # noqa: E402

WORKSPACE = os.environ.get("TOKENSAFE_CERT_WORKSPACE") or os.getcwd()
READ_ONLY = os.environ.get("TOKENSAFE_CERT_READ_ONLY") == "1"
QUERY_DISABLED = os.environ.get("TOKENSAFE_CERT_QUERY_DISABLED") == "1"

mounted = mount_tokensafe(
    get_wsgi_application(),
    db_engine=engine,
    auto_discover=False,
    project_root=WORKSPACE,
    read_only=READ_ONLY,
    permissions={"query": False} if QUERY_DISABLED else None,
)
application = mounted.application

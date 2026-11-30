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
from sqlalchemy.orm import Session  # noqa: E402

from cert_app_django_engine import engine  # noqa: E402
from tokensafe_python.adapters.django import mount_tokensafe  # noqa: E402
from tokensafe_python.core.sandbox_session import (  # noqa: E402
    bind_sandbox_session,
    reset_sandbox_session,
)

WORKSPACE = os.environ.get("TOKENSAFE_CERT_WORKSPACE") or os.getcwd()
READ_ONLY = os.environ.get("TOKENSAFE_CERT_READ_ONLY") == "1"
QUERY_DISABLED = os.environ.get("TOKENSAFE_CERT_QUERY_DISABLED") == "1"


def sandbox_run(dispatch):
    """§4.5: one transaction on the app's own session, always rolled back.

    The WSGI executor calls this inside its worker thread, so the connection and
    the dispatched request share one thread (SQLite requires it).
    """
    with engine.connect() as connection:
        transaction = connection.begin()
        session = Session(bind=connection)
        token = bind_sandbox_session(session)
        try:
            dispatch()
        finally:
            reset_sandbox_session(token)
            session.close()
            transaction.rollback()
    return {"rolled_back": True}


mounted = mount_tokensafe(
    get_wsgi_application(),
    db_engine=engine,
    sandbox_run=sandbox_run,
    auto_discover=True,
    project_root=WORKSPACE,
    host=os.environ.get("TOKENSAFE_CERT_HOST", "127.0.0.1"),
    port=int(os.environ.get("TOKENSAFE_CERT_PORT", "8000")),
    read_only=READ_ONLY,
    permissions={"query": False} if QUERY_DISABLED else None,
)
application = mounted.application

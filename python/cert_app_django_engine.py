"""The SQLAlchemy engine the Django certification app exposes to the adapter.

Kept in its own module so the views, the URLconf and the WSGI entry can import it
without a circular import (the URLconf must not import the module that runs
``django.setup()``).
"""

import os
import tempfile

from sqlalchemy import create_engine, text

DB_DIR = os.environ.get("TOKENSAFE_CERT_DB_DIR") or tempfile.mkdtemp(prefix="oumv-django-db-")
DB_PATH = os.path.join(DB_DIR, "cert.sqlite")

engine = create_engine(f"sqlite:///{DB_PATH}")
with engine.begin() as connection:
    connection.execute(text("CREATE TABLE IF NOT EXISTS cert_probe (id INTEGER PRIMARY KEY, v INTEGER)"))
    connection.execute(text("INSERT OR IGNORE INTO cert_probe (id, v) VALUES (1, 0)"))

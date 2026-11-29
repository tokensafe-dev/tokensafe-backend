"""Live Flask application for python/certify-flask.sh.

A real Flask app (Jinja-free, two routes and a DB probe) that mounts the adapter
exactly as an adopter would: ``mount_tokensafe(app)`` wraps ``app.wsgi_app`` and
discovers the SQLAlchemy engine Flask-SQLAlchemy would leave on
``app.extensions``. Workspace comes from TOKENSAFE_CERT_WORKSPACE; the script
serves this module with werkzeug and points oumv-certify at it.
"""

import os
import tempfile

from flask import Flask, jsonify, request
from sqlalchemy import create_engine, text

from tokensafe_python.adapters.flask import mount_tokensafe

WORKSPACE = os.environ.get("TOKENSAFE_CERT_WORKSPACE") or os.getcwd()
# The database lives OUTSIDE the workspace: SQLite touches its file (journal, WAL,
# mtime) on every connection, and the §4.1 workspace digest would flap, turning a
# matching ifVersion into a false -32010. The .NET harness hit the same trap.
DB_DIR = os.environ.get("TOKENSAFE_CERT_DB_DIR") or tempfile.mkdtemp(prefix="oumv-flask-db-")
DB_PATH = os.path.join(DB_DIR, "cert.sqlite")
READ_ONLY = os.environ.get("TOKENSAFE_CERT_READ_ONLY") == "1"
QUERY_DISABLED = os.environ.get("TOKENSAFE_CERT_QUERY_DISABLED") == "1"

engine = create_engine(f"sqlite:///{DB_PATH}")
with engine.begin() as connection:
    connection.execute(text("CREATE TABLE IF NOT EXISTS cert_probe (id INTEGER PRIMARY KEY, v INTEGER)"))
    connection.execute(text("INSERT OR IGNORE INTO cert_probe (id, v) VALUES (1, 0)"))


class _FlaskSqlAlchemyShim:
    """The attribute layout ``flask_sqlalchemy`` leaves in ``app.extensions``."""

    def __init__(self, engine):
        self.engine = engine


app = Flask(__name__)


@app.get("/health")
def health():
    """Liveness probe the certification reads as a plain route."""
    return jsonify({"status": "ok"})


@app.get("/api/v1/orders")
def list_orders():
    with engine.connect() as connection:
        rows = connection.execute(text("SELECT id, v FROM cert_probe")).all()
    return jsonify({"orders": [{"id": row[0], "v": row[1]} for row in rows]})


@app.post("/api/v1/orders")
def create_order():
    payload = request.get_json(silent=True) or {}
    return jsonify({"id": 1, "order": payload}), 201


@app.post("/__oumv_sandbox_probe")
def sandbox_probe():
    if request.headers.get("X-TokenSafe-Dry-Run") != "true":
        return jsonify({"error": "dry-run header required"}), 400
    with engine.connect() as connection:
        transaction = connection.begin()
        connection.execute(text("UPDATE cert_probe SET v = 1 WHERE id = 1"))
        transaction.rollback()
    return jsonify({"ok": True})


# The adapter discovers the engine from the extension a Flask-SQLAlchemy app
# leaves behind, so the certificate proves that lookup rather than a direct pass.
app.extensions["sqlalchemy"] = _FlaskSqlAlchemyShim(engine)

mounted = mount_tokensafe(
    app,
    auto_discover=False,
    project_root=WORKSPACE,
    read_only=READ_ONLY,
    permissions={"query": False} if QUERY_DISABLED else None,
)

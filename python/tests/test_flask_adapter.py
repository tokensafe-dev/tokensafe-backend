"""The Flask adapter over WSGI: handshake, L1 discovery, read-only absence."""

import json

from flask import Flask, jsonify

from tokensafe_python.adapters.flask import discover_db_engine, mount_tokensafe


def _app(tmp_path, **kwargs):
    app = Flask(__name__)

    @app.get("/api/v1/orders")
    def list_orders():
        """Lists orders."""
        return jsonify({"orders": []})

    @app.post("/api/v1/orders")
    def create_order():
        return jsonify({"id": 1}), 201

    mount_tokensafe(app, auto_discover=False, project_root=str(tmp_path), **kwargs)
    return app


def _rpc(app, method, params=None):
    body = dict(params or {})
    # Wire 1.11.0: a metered runtime requires a handshake session on every call.
    if method not in ("oumv/handshake", "oumv/disconnect") and "sessionId" not in body:
        handshake = app.test_client().post(
            "/__oumv/rpc",
            json={"jsonrpc": "2.0", "id": 0, "method": "oumv/handshake", "params": {}},
        ).get_json()
        session_id = (handshake.get("result") or {}).get("sessionId")
        if session_id:
            body["sessionId"] = session_id
    response = app.test_client().post(
        "/__oumv/rpc",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": body},
    )
    return response.get_json()


def test_handshake_serves_wire_1_8_and_discovers_routes(tmp_path):
    app = _app(tmp_path)
    handshake = _rpc(app, "oumv/handshake", {"protocolVersion": "1.11.0"})["result"]
    assert handshake["protocolVersion"] == "1.11.0"
    assert handshake["profile"] == "backend"
    assert handshake["runtimeInfo"]["framework"] == "flask"
    assert handshake["rateLimit"]["requests"] == 600
    assert "sse" not in handshake["capabilities"]["transports"]

    surface = _rpc(app, "oumv/observe", {"level": "L1"})["result"]
    routes = {f"{entry['method']} {entry['path']}" for entry in surface["data"]["endpoints"]}
    assert {"GET /api/v1/orders", "POST /api/v1/orders"} <= routes
    assert not any("__oumv" in route for route in routes)


def test_read_only_deployment_removes_the_writing_methods(tmp_path):
    app = _app(tmp_path, read_only=True)
    handshake = _rpc(app, "oumv/handshake", {})["result"]
    assert handshake["capabilities"]["readOnly"] is True
    assert "mutate" not in handshake["capabilities"]
    refused = _rpc(app, "oumv/applyEdit", {"path": "x.py", "replacement": "value = 1\n"})
    assert refused["error"]["code"] == -32601


def test_discover_db_engine_reads_the_flask_sqlalchemy_layout():
    class _Engine:
        def connect(self):  # pragma: no cover - shape only
            raise NotImplementedError

    class _Extension:
        def __init__(self):
            self.engine = _Engine()

    app = Flask(__name__)
    app.extensions["sqlalchemy"] = _Extension()
    assert discover_db_engine(app) is app.extensions["sqlalchemy"].engine
    assert discover_db_engine(Flask("plain")) is None

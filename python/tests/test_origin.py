"""Origin / Host gate on every OUMV binding (cross-site + DNS rebinding).

A web page the developer visits must not be able to read source or apply edits
through the localhost runtime: a foreign ``Origin`` is refused with 403 and no
CORS headers (preflight, POST, SSE, health), a foreign WebSocket upgrade is
closed with 1008 before accept, and without a configured token a non-loopback
``Host`` (DNS rebinding) is refused too. Requests without ``Origin`` — agents,
curl, the gateway — are unaffected.
"""

import io
import json

import pytest
from fastapi import FastAPI
from flask import Flask
from starlette.applications import Starlette
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from tokensafe_python.adapters._origin import OriginPolicy, is_loopback_hostname
from tokensafe_python.adapters.fastapi import mount_tokensafe as mount_asgi
from tokensafe_python.adapters.flask import mount_tokensafe as mount_flask

TOKEN = "oumv-origin-token"
EVIL = "https://evil.example"
RPC = {"jsonrpc": "2.0", "id": 1, "method": "oumv/observe", "params": {"level": "L0"}}
# Starlette's TestClient ignores base_url for WebSockets (it joins onto
# ws://testserver), so the socket URL names the loopback host explicitly.
WS_URL = "ws://127.0.0.1:8000/__oumv/rpc"
PREFLIGHT = {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type"}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    # The suite-wide conftest allowlists the test clients' virtual hosts; this
    # module addresses the app as 127.0.0.1 and opts back in where it needs to.
    monkeypatch.delenv("OUMV_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("OUMV_ALLOWED_ORIGINS", raising=False)
    monkeypatch.delenv("TOKENSAFE_OUMV_AUTH_TOKEN", raising=False)


def _no_cors(response) -> bool:
    return not any(key.lower().startswith("access-control-") for key in response.headers.keys())


# -- the shared policy --------------------------------------------------------


@pytest.mark.parametrize(
    "origin",
    ["http://localhost", "http://localhost:5173", "https://app.localhost:8443",
     "http://127.0.0.1:3000", "http://127.8.9.10", "http://[::1]:8080"],
)
def test_loopback_origins_are_accepted(origin):
    assert OriginPolicy().origin_allowed(origin)


@pytest.mark.parametrize(
    "origin",
    ["null", "NULL", EVIL, "http://localhost.evil.example", "http://127.0.0.1.nip.io",
     "file://localhost", "ws://localhost", "http://user@localhost", "http://[::2]"],
)
def test_foreign_and_null_origins_are_rejected(origin):
    assert not OriginPolicy().origin_allowed(origin)


def test_allowlisted_origin_matches_exactly(monkeypatch):
    policy = OriginPolicy(allowed_origins=["https://app.example"])
    assert policy.origin_allowed("https://app.example")
    assert policy.origin_allowed("https://APP.example/")
    assert not policy.origin_allowed("https://app.example.evil")
    assert not policy.origin_allowed("http://app.example")
    monkeypatch.setenv("OUMV_ALLOWED_ORIGINS", " https://a.example , https://b.example ")
    assert OriginPolicy().origin_allowed("https://b.example")


def test_loopback_hostname_rules():
    for host in ("localhost", "LOCALHOST.", "x.localhost", "127.0.0.1", "127.255.0.1", "[::1]", "::1"):
        assert is_loopback_hostname(host), host
    for host in ("evil.example", "localhost.evil", "10.0.0.1", "0.0.0.0", "", None):
        assert not is_loopback_hostname(host), host


# -- ASGI (FastAPI + Starlette share the binding; both are exercised) ---------


@pytest.fixture(params=["fastapi", "starlette"])
def asgi(request, tmp_path):
    app = FastAPI() if request.param == "fastapi" else Starlette()
    mount_asgi(app, auto_discover=False, project_root=str(tmp_path),
               allowed_origins=["https://app.example"])
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        yield client


def test_asgi_foreign_origin_rejected_on_post_options_sse_health(asgi):
    for response in (
        asgi.post("/__oumv/rpc", json=RPC, headers={"Origin": EVIL}),
        asgi.options("/__oumv/rpc", headers={"Origin": EVIL, **PREFLIGHT}),
        asgi.get("/__oumv/events", headers={"Origin": EVIL}),
        asgi.get("/__oumv/health", headers={"Origin": EVIL}),
    ):
        assert response.status_code == 403, response.request.method
        assert response.json()["error"]["code"] == -32007
        assert _no_cors(response)


def test_asgi_null_origin_rejected(asgi):
    response = asgi.post("/__oumv/rpc", json=RPC, headers={"Origin": "null"})
    assert response.status_code == 403
    assert _no_cors(response)
    assert asgi.options("/__oumv/rpc", headers={"Origin": "null", **PREFLIGHT}).status_code == 403


def test_asgi_foreign_origin_websocket_closed_before_accept(asgi):
    for origin in (EVIL, "null"):
        with pytest.raises(WebSocketDisconnect) as refused:
            with asgi.websocket_connect(WS_URL, headers={"Origin": origin}):
                pass
        assert refused.value.code == 1008


def test_asgi_loopback_origin_accepted_and_reflected(asgi):
    origin = "http://localhost:5173"
    preflight = asgi.options("/__oumv/rpc", headers={"Origin": origin, **PREFLIGHT})
    assert preflight.status_code == 204
    assert preflight.headers["access-control-allow-origin"] == origin
    assert preflight.headers["vary"] == "Origin"
    assert "POST" in preflight.headers["access-control-allow-methods"]

    # Wire 1.11.0: the metered observe carries the handshake session (same Origin).
    handshake = asgi.post(
        "/__oumv/rpc",
        json={"jsonrpc": "2.0", "id": "session", "method": "oumv/handshake", "params": {}},
        headers={"Origin": origin},
    )
    session_id = handshake.json()["result"]["sessionId"]
    rpc = {**RPC, "params": {**(RPC.get("params") or {}), "sessionId": session_id}}
    response = asgi.post("/__oumv/rpc", json=rpc, headers={"Origin": origin})
    assert response.status_code == 200
    assert response.json()["result"]["level"] == "L0"
    assert response.headers["access-control-allow-origin"] == origin
    assert response.headers["vary"] == "Origin"

    with asgi.websocket_connect(WS_URL, headers={"Origin": "http://[::1]:3000"}) as ws:
        ws.send_json({"jsonrpc": "2.0", "id": 1, "method": "oumv/handshake", "params": {}})
        assert ws.receive_json()["result"]["profile"] == "backend"


def test_asgi_no_origin_is_unaffected(asgi):
    response = asgi.post("/__oumv/rpc", json=RPC)
    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers
    assert asgi.get("/__oumv/health").status_code == 200
    with asgi.websocket_connect(WS_URL) as ws:
        ws.send_json({"jsonrpc": "2.0", "id": 1, "method": "oumv/handshake", "params": {}})
        assert "result" in ws.receive_json()


def test_asgi_allowlisted_origin_accepted(asgi, monkeypatch):
    response = asgi.post("/__oumv/rpc", json=RPC, headers={"Origin": "https://app.example"})
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "https://app.example"

    monkeypatch.setenv("OUMV_ALLOWED_ORIGINS", "https://ide.example")
    preflight = asgi.options("/__oumv/rpc", headers={"Origin": "https://ide.example", **PREFLIGHT})
    assert preflight.status_code == 204
    assert preflight.headers["access-control-allow-origin"] == "https://ide.example"


def test_asgi_sse_with_accepted_origin_reaches_auth(asgi, monkeypatch):
    # A refused credential on an accepted origin is the §12 401, CORS-readable.
    monkeypatch.setenv("TOKENSAFE_OUMV_AUTH_TOKEN", TOKEN)
    response = asgi.get("/__oumv/events", headers={"Origin": "http://localhost:5173"})
    assert response.status_code == 401
    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"


def test_asgi_rebinding_host_rejected_without_token_accepted_with_token(asgi, monkeypatch):
    evil_host = {"Host": "evil.example"}
    refused = asgi.post("/__oumv/rpc", json=RPC, headers=evil_host)
    assert refused.status_code == 403
    assert _no_cors(refused)
    assert asgi.get("/__oumv/events", headers=evil_host).status_code == 403
    with pytest.raises(WebSocketDisconnect) as closed:
        with asgi.websocket_connect(WS_URL, headers=evil_host):
            pass
    assert closed.value.code == 1008

    monkeypatch.setenv("OUMV_ALLOWED_HOSTS", "evil.example")
    assert asgi.post("/__oumv/rpc", json=RPC, headers=evil_host).status_code == 200
    monkeypatch.delenv("OUMV_ALLOWED_HOSTS")

    monkeypatch.setenv("TOKENSAFE_OUMV_AUTH_TOKEN", TOKEN)
    accepted = asgi.post("/__oumv/rpc", json=RPC, headers={**evil_host, "X-OUMV-Session-Token": TOKEN})
    assert accepted.status_code == 200
    # The token still matters: a missing credential is the §12 refusal, not a pass.
    assert asgi.post("/__oumv/rpc", json=RPC, headers=evil_host).status_code == 401


def test_asgi_host_allowlist_keyword(tmp_path):
    app = FastAPI()
    mount_asgi(app, auto_discover=False, project_root=str(tmp_path), allowed_hosts=["dev.box"])
    with TestClient(app, base_url="http://dev.box:8000") as client:
        assert client.post("/__oumv/rpc", json=RPC).status_code == 200
    with TestClient(app, base_url="http://other.box:8000") as client:
        assert client.post("/__oumv/rpc", json=RPC).status_code == 403


# -- WSGI (Flask through its test client, Django through a raw environ) -------


@pytest.fixture
def flask_client(tmp_path):
    app = Flask(__name__)
    mount_flask(app, auto_discover=False, project_root=str(tmp_path),
                allowed_origins=["https://app.example"])
    return app.test_client()


def test_wsgi_foreign_origin_rejected_on_post_options_health(flask_client):
    for response in (
        flask_client.post("/__oumv/rpc", json=RPC, headers={"Origin": EVIL}),
        flask_client.options("/__oumv/rpc", headers={"Origin": EVIL, **PREFLIGHT}),
        flask_client.get("/__oumv/health", headers={"Origin": EVIL}),
        flask_client.post("/__oumv/rpc", json=RPC, headers={"Origin": "null"}),
    ):
        assert response.status_code == 403
        assert response.get_json()["error"]["code"] == -32007
        assert _no_cors(response)


def test_wsgi_loopback_origin_accepted_and_reflected(flask_client):
    origin = "http://127.0.0.1:5173"
    preflight = flask_client.options("/__oumv/rpc", headers={"Origin": origin, **PREFLIGHT})
    assert preflight.status_code == 204
    assert preflight.headers["Access-Control-Allow-Origin"] == origin
    assert preflight.headers["Vary"] == "Origin"

    response = flask_client.post("/__oumv/rpc", json=RPC, headers={"Origin": origin})
    assert response.status_code == 200
    assert response.headers["Access-Control-Allow-Origin"] == origin
    assert response.headers["Vary"] == "Origin"


def test_wsgi_no_origin_and_allowlisted_origin_accepted(flask_client, monkeypatch):
    plain = flask_client.post("/__oumv/rpc", json=RPC)
    assert plain.status_code == 200
    assert "Access-Control-Allow-Origin" not in plain.headers

    allowed = flask_client.post("/__oumv/rpc", json=RPC, headers={"Origin": "https://app.example"})
    assert allowed.status_code == 200
    assert allowed.headers["Access-Control-Allow-Origin"] == "https://app.example"

    monkeypatch.setenv("OUMV_ALLOWED_ORIGINS", "https://ide.example")
    assert flask_client.post("/__oumv/rpc", json=RPC, headers={"Origin": "https://ide.example"}).status_code == 200


def test_wsgi_rebinding_host_rejected_without_token_accepted_with_token(flask_client, monkeypatch):
    evil = {"Host": "evil.example"}
    refused = flask_client.post("/__oumv/rpc", json=RPC, headers=evil)
    assert refused.status_code == 403
    assert _no_cors(refused)

    monkeypatch.setenv("TOKENSAFE_OUMV_AUTH_TOKEN", TOKEN)
    accepted = flask_client.post("/__oumv/rpc", json=RPC, headers={**evil, "X-OUMV-Session-Token": TOKEN})
    assert accepted.status_code == 200
    assert flask_client.post("/__oumv/rpc", json=RPC, headers=evil).status_code == 401


def _django_call(application, *, host, origin=None, method="POST"):
    payload = json.dumps(RPC).encode()
    captured = {}

    def start_response(status, headers):
        captured["status"] = int(status.split()[0])
        captured["headers"] = dict(headers)

    environ = {
        "REQUEST_METHOD": method,
        "PATH_INFO": "/__oumv/rpc",
        "CONTENT_TYPE": "application/json",
        "CONTENT_LENGTH": str(len(payload)),
        "wsgi.input": io.BytesIO(payload),
        "wsgi.url_scheme": "http",
        "SERVER_NAME": host,
        "SERVER_PORT": "8000",
        "HTTP_HOST": f"{host}:8000",
    }
    if origin is not None:
        environ["HTTP_ORIGIN"] = origin
    b"".join(application(environ, start_response))
    return captured["status"], captured["headers"]


def test_django_binding_applies_the_same_gate(tmp_path, monkeypatch):
    import os

    import django

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "cert_app_django_settings")
    django.setup()
    from django.core.wsgi import get_wsgi_application

    from tokensafe_python.adapters.django import mount_tokensafe as mount_django

    application = mount_django(get_wsgi_application(), auto_discover=False,
                               project_root=str(tmp_path)).application

    assert _django_call(application, host="localhost")[0] == 200
    status, headers = _django_call(application, host="localhost", origin=EVIL)
    assert status == 403 and "Access-Control-Allow-Origin" not in headers
    assert _django_call(application, host="localhost", origin=EVIL, method="OPTIONS")[0] == 403
    status, headers = _django_call(application, host="localhost", origin="http://localhost:3000")
    assert status == 200 and headers["Access-Control-Allow-Origin"] == "http://localhost:3000"
    assert _django_call(application, host="evil.example")[0] == 403
    monkeypatch.setenv("OUMV_ALLOWED_HOSTS", "evil.example")
    assert _django_call(application, host="evil.example")[0] == 200

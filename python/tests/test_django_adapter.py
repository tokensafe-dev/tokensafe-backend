"""The Django adapter over WSGI: handshake, URL discovery, read-only absence."""

import os
import threading
import time

import django
import pytest


@pytest.fixture(scope="module", autouse=True)
def _django_settings():
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "cert_app_django_settings")
    django.setup()


def _application(tmp_path, **kwargs):
    from django.core.wsgi import get_wsgi_application

    from tokensafe_python.adapters.django import mount_tokensafe

    mounted = mount_tokensafe(
        get_wsgi_application(),
        auto_discover=False,
        project_root=str(tmp_path),
        **kwargs,
    )
    return mounted.application


def _rpc(application, method, params=None):
    import json

    def call(rpc_method, rpc_params):
        payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": rpc_method, "params": rpc_params or {}}).encode()
        captured = {}

        def start_response(status, headers):
            captured["status"] = status

        environ = {
            "REQUEST_METHOD": "POST",
            "PATH_INFO": "/__oumv/rpc",
            "CONTENT_TYPE": "application/json",
            "CONTENT_LENGTH": str(len(payload)),
            "wsgi.input": __import__("io").BytesIO(payload),
            "wsgi.url_scheme": "http",
            "SERVER_NAME": "testserver",
            "SERVER_PORT": "80",
            # HTTP/1.1 always carries Host; the guard now refuses a request without it.
            "HTTP_HOST": "127.0.0.1:8000",
        }
        body = b"".join(application(environ, start_response))
        return json.loads(body.decode())

    body = dict(params or {})
    # Wire 1.11.0: a metered runtime requires a handshake session on every call.
    if method not in ("oumv/handshake", "oumv/disconnect") and "sessionId" not in body:
        handshake = call("oumv/handshake", {})
        session_id = (handshake.get("result") or {}).get("sessionId")
        if session_id:
            body["sessionId"] = session_id
    return call(method, body)


def test_handshake_serves_wire_1_8_and_discovers_urls(tmp_path):
    application = _application(tmp_path)
    handshake = _rpc(application, "oumv/handshake", {"protocolVersion": "1.11.0"})["result"]
    assert handshake["protocolVersion"] == "1.11.0"
    assert handshake["runtimeInfo"]["framework"] == "django"
    assert "sse" not in handshake["capabilities"]["transports"]

    surface = _rpc(application, "oumv/observe", {"level": "L1"})["result"]
    routes = {f"{entry['method']} {entry['path']}" for entry in surface["data"]["endpoints"]}
    assert "/api/v1/orders" in " ".join(routes)
    assert not any("__oumv" in route for route in routes)


def test_verify_dispatch_uses_the_configured_host(tmp_path):
    from django.core.wsgi import get_wsgi_application
    from django.test import override_settings

    from tokensafe_python.adapters.django import mount_tokensafe

    mounted = mount_tokensafe(
        get_wsgi_application(),
        auto_discover=False,
        project_root=str(tmp_path),
        host="app.local",
        port=8000,
    )
    # A real deployment allowlists its own host only; "testserver" is 400.
    with override_settings(ALLOWED_HOSTS=["app.local"]):
        _payload, status = mounted._dispatch("/api/v1/orders", "GET", None, {}, {}, False)
    assert status == 200


def test_read_only_deployment_removes_the_writing_methods(tmp_path):
    application = _application(tmp_path, read_only=True)
    handshake = _rpc(application, "oumv/handshake", {})["result"]
    assert handshake["capabilities"]["readOnly"] is True
    refused = _rpc(application, "oumv/applyEdit", {"path": "x.py", "replacement": "value = 1\n"})
    assert refused["error"]["code"] == -32601


def test_cancel_that_arrives_before_registration_still_cancels_the_build(tmp_path):
    """§3 over WSGI: the cancel and its build are two threads, in either order.

    A threaded WSGI server can dispatch the cancel before the build it targets
    was registered — the pre-``asyncio.run`` registration window. The cancel must
    wait out that window and still answer `cancelled=true`, and the build must
    answer -32008 reason="cancelled". A cancel for the finished build stays a
    `finished` result.
    """
    from django.core.wsgi import get_wsgi_application

    from tokensafe_python.adapters.django import mount_tokensafe

    mounted = mount_tokensafe(
        get_wsgi_application(),
        auto_discover=False,
        project_root=str(tmp_path),
    )
    mounted.runtime.build_command = "sleep 1"
    session_id = _rpc(mounted.application, "oumv/handshake", {})["result"]["sessionId"]

    built: dict = {}

    def run_build() -> None:
        # The cancel below reaches the adapter first; the build registers after it.
        time.sleep(0.1)
        built["reply"] = _rpc(
            mounted.application,
            "oumv/build",
            {"sessionId": session_id, "requestId": "op-race"},
        )

    worker = threading.Thread(target=run_build)
    worker.start()
    cancel = _rpc(
        mounted.application,
        "oumv/cancel",
        {"sessionId": session_id, "requestId": "op-race"},
    )
    worker.join(10)
    assert not worker.is_alive()

    assert cancel["result"] == {"cancelled": True, "requestId": "op-race"}
    assert built["reply"]["error"]["code"] == -32008
    assert built["reply"]["error"]["data"]["reason"] == "cancelled"

    late = _rpc(
        mounted.application,
        "oumv/cancel",
        {"sessionId": session_id, "requestId": "op-race"},
    )
    assert late["result"] == {"cancelled": False, "requestId": "op-race", "finished": True}

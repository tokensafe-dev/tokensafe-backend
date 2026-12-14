"""P0-2/P0-5: deployment gate and §14.3 build allowlist for the Python adapters."""

import json
import os

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tokensafe_python.adapters.fastapi import mount_tokensafe
from tokensafe_python.core.session import descriptor_path
from tokensafe_python.env import in_process_peer_allowed, is_loopback_host


def _app(tmp_path):
    app = FastAPI()
    mount_tokensafe(app, auto_discover=False, project_root=str(tmp_path))
    return app


async def _call(app, method, params=None, *, headers=None, client=("127.0.0.1", 1234)):
    transport = httpx.ASGITransport(app=app, client=client)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        body = dict(params or {})
        # Wire 1.11.0: a metered runtime requires a handshake session on every call.
        if method not in ("oumv/handshake", "oumv/disconnect") and "sessionId" not in body:
            handshake = await http.post(
                "/__oumv/rpc",
                json={"jsonrpc": "2.0", "id": 0, "method": "oumv/handshake", "params": {}},
                headers=headers or {},
            )
            session_id = (handshake.json().get("result") or {}).get("sessionId")
            if session_id:
                body["sessionId"] = session_id
        response = await http.post(
            "/__oumv/rpc",
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": body},
            headers=headers or {},
        )
        return response


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ("APP_ENV", "ENVIRONMENT", "FLASK_ENV", "DJANGO_ENV", "ENV"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("TOKENSAFE_OUMV_ENABLED", raising=False)
    monkeypatch.delenv("TOKENSAFE_OUMV_AUTH_TOKEN", raising=False)
    # The suite-wide opt-in for in-process peers is off unless a test turns it on.
    monkeypatch.delenv("TOKENSAFE_OUMV_IN_PROCESS", raising=False)


def test_is_loopback_host_is_fail_closed():
    assert is_loopback_host("127.0.0.1") is True
    assert is_loopback_host("::1") is True
    assert is_loopback_host("localhost") is True
    assert is_loopback_host("203.0.113.9") is False
    # An absent peer and a non-IP peer are not loopback without the opt-in.
    assert is_loopback_host("") is False
    assert is_loopback_host(None) is False
    assert is_loopback_host("testclient") is False
    assert is_loopback_host("", allow_in_process=True) is True
    assert is_loopback_host("testclient", allow_in_process=True) is True
    assert in_process_peer_allowed({"TOKENSAFE_OUMV_IN_PROCESS": "1"}) is True
    assert in_process_peer_allowed({}) is False


@pytest.mark.asyncio
async def test_in_process_peer_needs_explicit_opt_in(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_ENV", "development")
    app = _app(tmp_path)
    refused = await _call(app, "oumv/handshake", client=("testclient", 50000))
    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == -32007

    monkeypatch.setenv("TOKENSAFE_OUMV_IN_PROCESS", "1")
    assert (await _call(app, "oumv/handshake", client=("testclient", 50000))).status_code == 200


@pytest.mark.asyncio
async def test_refused_deployment_writes_no_discovery_descriptor(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("TOKENSAFE_HOME", str(home))
    monkeypatch.setenv("APP_ENV", "production")
    path = descriptor_path(str(tmp_path))
    app = FastAPI()
    mount_tokensafe(app, auto_discover=True, project_root=str(tmp_path))
    # The startup hook is what writes the descriptor; a refused tier must not.
    with TestClient(app):
        assert not os.path.exists(path)

    # The same mount in a development tier does advertise itself. The descriptor
    # is removed on shutdown, so the assertion runs while the runtime is up.
    monkeypatch.setenv("APP_ENV", "development")
    app = FastAPI()
    mount_tokensafe(app, auto_discover=True, project_root=str(tmp_path))
    with TestClient(app):
        assert os.path.exists(path)


@pytest.mark.asyncio
async def test_production_without_token_answers_404(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    response = await _call(_app(tmp_path), "oumv/handshake")
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_production_with_token_mounts_and_requires_it(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("TOKENSAFE_OUMV_AUTH_TOKEN", "session-secret")
    app = _app(tmp_path)
    assert (await _call(app, "oumv/handshake")).status_code == 401
    ok = await _call(app, "oumv/handshake", headers={"X-OUMV-Session-Token": "session-secret"})
    assert ok.status_code == 200
    assert ok.json()["result"]["protocolVersion"] == "1.11.0"


@pytest.mark.asyncio
async def test_explicit_disable_wins_in_development(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("TOKENSAFE_OUMV_ENABLED", "false")
    assert (await _call(_app(tmp_path), "oumv/handshake")).status_code == 404


@pytest.mark.asyncio
async def test_unset_tier_is_fail_closed(tmp_path):
    assert (await _call(_app(tmp_path), "oumv/handshake")).status_code == 404


@pytest.mark.asyncio
async def test_launcher_marker_names_a_tier_only_when_unset(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENSAFE_OUMV_AUTOMOUNT", "1")
    assert (await _call(_app(tmp_path), "oumv/handshake")).status_code == 200
    monkeypatch.setenv("APP_ENV", "production")
    assert (await _call(_app(tmp_path), "oumv/handshake")).status_code == 404


@pytest.mark.asyncio
async def test_tokenless_non_loopback_peer_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_ENV", "development")
    app = _app(tmp_path)
    refused = await _call(app, "oumv/handshake", client=("203.0.113.9", 4444))
    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == -32007
    assert (await _call(app, "oumv/handshake")).status_code == 200


@pytest.mark.asyncio
async def test_oversized_chunked_body_is_refused_without_content_length(tmp_path, monkeypatch):
    """§2.2: the streamed body is stopped at the ceiling, not buffered whole."""
    monkeypatch.setenv("APP_ENV", "development")
    import tokensafe_python.adapters._http_binding as binding_mod

    monkeypatch.setattr(binding_mod, "MAX_BODY_BYTES", 32)
    app = _app(tmp_path)

    async def body():
        yield b"x" * 8
        yield b"x" * 8
        yield b"x" * 64  # crosses the ceiling mid-stream

    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        response = await http.post(
            "/__oumv/rpc", content=body(), headers={"Content-Type": "application/json"}
        )
    assert response.status_code == 413


@pytest.mark.asyncio
async def test_build_command_must_be_allowlisted(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_ENV", "development")
    app = _app(tmp_path)
    refused = await _call(app, "oumv/build", {"command": "sh -c echo pwned"})
    error = refused.json()["error"]
    assert error["code"] == -32003
    assert error["data"]["reason"] == "build_command_not_allowed"

    baseline = await _call(app, "oumv/build", {"command": "false"})
    assert baseline.json()["result"]["status"] == "failed"

    policy = tmp_path / ".tokensafe"
    policy.mkdir()
    (policy / "oumv.json").write_text(
        json.dumps({"build": {"allowlist": ["python3 -c pass"]}}), encoding="utf-8"
    )
    still_refused = await _call(app, "oumv/build", {"command": "python3 -c pass"})
    assert still_refused.json()["error"]["code"] == -32003

    monkeypatch.setenv("TOKENSAFE_OUMV_ALLOW_REPO_BUILD", "1")
    allowed = await _call(app, "oumv/build", {"command": "python3 -c pass"})
    assert allowed.json()["result"]["status"] == "passed"

"""P0-2/P0-5: deployment gate and §14.3 build allowlist for the Python adapters."""

import json

import httpx
import pytest
from fastapi import FastAPI

from tokensafe_python.adapters.fastapi import mount_tokensafe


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
    allowed = await _call(app, "oumv/build", {"command": "python3 -c pass"})
    assert allowed.json()["result"]["status"] == "passed"

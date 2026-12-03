"""
Tests for real OCC source editing through the FastAPI-mounted OUMV runtime:
replaces the previous fabricated sha256 stub with genuine file edits,
version checks, syntax pre-flight, backups, and error codes.
"""

import hashlib
import os
import shutil
import tempfile

import httpx
import pytest
from fastapi import FastAPI

from tokensafe_python.adapters.fastapi import mount_tokensafe


@pytest.fixture
def occ_app(tmp_path):
    (tmp_path / "service.py").write_text("def compute():\n    return 1\n", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("plain text\n", encoding="utf-8")
    app = FastAPI()
    mount_tokensafe(app, auto_discover=False, project_root=str(tmp_path))
    return app, tmp_path


def _sha256_of(path) -> str:
    with open(path, "rb") as f:
        return "sha256:" + hashlib.sha256(f.read()).hexdigest()


async def _rpc(app, method: str, params: dict) -> dict:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Wire 1.11.0: a metered runtime requires a handshake session on every call.
        if method not in ("oumv/handshake", "oumv/disconnect") and "sessionId" not in params:
            handshake = await client.post(
                "/__oumv/rpc",
                json={"jsonrpc": "2.0", "id": 0, "method": "oumv/handshake", "params": {}},
            )
            session_id = (handshake.json().get("result") or {}).get("sessionId")
            if session_id:
                params = {**params, "sessionId": session_id}
        resp = await client.post(
            "/__oumv/rpc",
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        )
        return resp.json()


@pytest.mark.asyncio
async def test_credentials_are_not_served(occ_app):
    app, root = occ_app
    (root / ".env").write_text("SECRET=1\n", encoding="utf-8")
    resp = await _rpc(app, "oumv/getSource", {"path": ".env"})
    assert resp["error"]["code"] == -32003
    assert "credential" in resp["error"]["message"].lower()


@pytest.mark.asyncio
async def test_create_through_a_symlinked_directory_is_refused(occ_app, tmp_path_factory):
    app, root = occ_app
    outside = tmp_path_factory.mktemp("outside")
    os.symlink(outside, root / "escape")

    resp = await _rpc(
        app,
        "oumv/applyEdit",
        {"path": "escape/new.py", "mode": "create", "replacement": "x = 1\n"},
    )
    assert resp["error"]["code"] == -32003
    assert not (outside / "new.py").exists()

    nested = await _rpc(
        app,
        "oumv/applyEdit",
        {"path": "escape/missing/new.py", "mode": "create", "replacement": "x = 1\n"},
    )
    assert nested["error"]["code"] == -32003
    assert not (outside / "missing" / "new.py").exists()


@pytest.mark.asyncio
async def test_create_through_a_dangling_symlink_is_refused(occ_app, tmp_path_factory):
    """A dangling link used to be treated as a missing tail and re-appended lexically."""
    app, root = occ_app
    outside = tmp_path_factory.mktemp("outside")
    os.symlink(outside / "missing.py", root / "dangling")

    direct = await _rpc(app, "oumv/getSource", {"path": "dangling"})
    assert direct["error"]["code"] == -32003
    nested = await _rpc(
        app,
        "oumv/applyEdit",
        {"path": "dangling/child.py", "mode": "create", "replacement": "x = 1\n"},
    )
    assert nested["error"]["code"] == -32003
    assert not (outside / "missing.py").exists()


@pytest.mark.asyncio
async def test_credential_denylist_and_symlinked_credentials(occ_app):
    app, root = occ_app
    (root / ".env").write_text("SECRET=1\n", encoding="utf-8")
    for name in (".npmrc", ".pypirc", "credentials.json", "cert.pem", "signing.key", ".git/config",
                 ".tokensafe/keys/wire.pem", "secrets.yml", "secrets.yaml"):
        resp = await _rpc(app, "oumv/getSource", {"path": name})
        assert resp["error"]["code"] == -32003, name

    # A symlink to a credential file is judged on its real target.
    os.symlink(root / ".env", root / "alias.txt")
    alias = await _rpc(app, "oumv/getSource", {"path": "alias.txt"})
    assert alias["error"]["code"] == -32003


@pytest.mark.asyncio
async def test_idempotency_key_replays_only_identical_params(occ_app):
    app, root = occ_app
    handshake = await _rpc(app, "oumv/handshake", {})
    session_id = handshake["result"]["sessionId"]
    params = {
        "path": "idem.py",
        "mode": "create",
        "replacement": "X = 1\n",
        "idempotencyKey": "idem-1",
        "sessionId": session_id,
    }

    first = await _rpc(app, "oumv/applyEdit", dict(params))
    assert first["result"]["status"] == "APPLIED"

    # A retry may carry a new requestId: the mutation params are unchanged.
    replay = await _rpc(app, "oumv/applyEdit", {**params, "requestId": "retry-request"})
    assert replay["result"]["newVersion"] == first["result"]["newVersion"]
    assert replay["result"]["created"] is True

    conflict = await _rpc(app, "oumv/applyEdit", {**params, "replacement": "X = 2\n"})
    assert conflict["error"]["code"] == -32001
    assert conflict["error"]["data"]["reason"] == "idempotency_key_reused"
    assert (root / "idem.py").read_text(encoding="utf-8") == "X = 1\n"


@pytest.mark.asyncio
async def test_batch_write_failure_restores_earlier_files(occ_app):
    """A later item's write failure rewinds the batch atomically (no torn file)."""
    app, root = occ_app
    first = root / "batch_a.py"
    locked = root / "locked"
    second = locked / "batch_b.py"
    first.write_text("A = 1\n", encoding="utf-8")
    locked.mkdir()
    second.write_text("B = 1\n", encoding="utf-8")
    locked.chmod(0o555)
    try:
        response = await _rpc(
            app,
            "oumv/applyEdit",
            {
                "edits": [
                    {"path": "batch_a.py", "mode": "replace", "replacement": "A = 2\n",
                     "expectedVersion": _sha256_of(first)},
                    {"path": "locked/batch_b.py", "mode": "replace", "replacement": "B = 2\n",
                     "expectedVersion": _sha256_of(second)},
                ]
            },
        )
    finally:
        locked.chmod(0o755)

    assert response["error"]["code"] == -32603
    assert response["error"]["data"]["rolledBack"] is True
    assert first.read_text(encoding="utf-8") == "A = 1\n"
    assert second.read_text(encoding="utf-8") == "B = 1\n"


@pytest.mark.asyncio
async def test_concurrent_edits_with_one_version_do_not_lose_an_update(occ_app):
    import asyncio

    app, root = occ_app
    version = _sha256_of(root / "service.py")
    params = {
        "path": "service.py",
        "replacement": "def compute():\n    return 2\n",
        "expectedVersion": version,
    }

    first, second = await asyncio.gather(
        _rpc(app, "oumv/applyEdit", dict(params)),
        _rpc(app, "oumv/applyEdit", dict(params)),
    )
    # This handler emits both keys with null on the unused side, so test the value.
    statuses = sorted("APPLIED" if r.get("result") is not None else "ERROR" for r in (first, second))
    assert statuses == ["APPLIED", "ERROR"], (first, second)
    errors = [r for r in (first, second) if r.get("result") is None]
    assert errors[0]["error"]["code"] == -32001
    assert (root / "service.py").read_text(encoding="utf-8") == "def compute():\n    return 2\n"


@pytest.mark.asyncio
async def test_version_probe_without_replacement(occ_app):
    app, root = occ_app
    body = await _rpc(app, "oumv/applyEdit", {"path": "service.py"})
    result = body["result"]
    assert result["status"] == "CURRENT"
    # Real sha256 of the on-disk content, not a fabricated token
    assert result["version"] == _sha256_of(root / "service.py")


@pytest.mark.asyncio
async def test_real_edit_returns_true_occ_version(occ_app):
    app, root = occ_app
    body = await _rpc(app, "oumv/applyEdit", {
        "path": "service.py",
        "replacement": "def compute():\n    return 2\n",
        "expectedVersion": _sha256_of(root / "service.py"),
    })
    result = body["result"]
    assert result["status"] == "APPLIED"
    assert "mode" not in result and "version" not in result, "deprecated keys must not be emitted"
    # The returned version must match the actually-written content
    assert result["newVersion"] == _sha256_of(root / "service.py")
    with open(root / "service.py", encoding="utf-8") as f:
        assert f.read() == "def compute():\n    return 2\n"
    # Syntax pre-flight ran for .py
    assert result["syntaxCheck"]["status"] == "passed"
    assert result["syntaxCheck"]["tool"] == "python-ast"
    # Backup of the previous content exists
    assert result["backupPath"]
    with open(result["backupPath"], encoding="utf-8") as f:
        assert f.read() == "def compute():\n    return 1\n"


@pytest.mark.asyncio
async def test_occ_conflict_returns_32001(occ_app):
    app, root = occ_app
    body = await _rpc(app, "oumv/applyEdit", {
        "path": "service.py",
        "replacement": "def compute():\n    return 3\n",
        "expectedVersion": "sha256:deadbeef",
    })
    err = body["error"]
    assert err["code"] == -32001
    assert "CONFLICT_DETECTED" in err["message"]
    # File untouched
    with open(root / "service.py", encoding="utf-8") as f:
        assert f.read() == "def compute():\n    return 1\n"


@pytest.mark.asyncio
async def test_syntax_guard_returns_32002(occ_app):
    app, root = occ_app
    body = await _rpc(app, "oumv/applyEdit", {
        "path": "service.py",
        "replacement": "def broken(:\n    return 0\n",
        "expectedVersion": _sha256_of(root / "service.py"),
    })
    err = body["error"]
    assert err["code"] == -32002
    assert "SYNTAX_ERROR" in err["message"]
    assert err["data"]["syntaxCheck"]["status"] == "failed"
    # File untouched
    with open(root / "service.py", encoding="utf-8") as f:
        assert f.read() == "def compute():\n    return 1\n"


@pytest.mark.asyncio
async def test_path_traversal_returns_32003(occ_app):
    app, root = occ_app
    body = await _rpc(app, "oumv/applyEdit", {
        "path": "../outside.py",
        "replacement": "x = 1\n",
    })
    err = body["error"]
    assert err["code"] == -32003
    assert "SECURITY_VIOLATION" in err["message"]


@pytest.mark.asyncio
async def test_missing_file_returns_32009(occ_app):
    app, root = occ_app
    body = await _rpc(app, "oumv/applyEdit", {"path": "ghost.py", "replacement": "x = 1\n"})
    err = body["error"]
    assert err["code"] == -32009
    assert "RESOURCE_NOT_FOUND" in err["message"]


@pytest.mark.asyncio
async def test_missing_expected_version_returns_32011(occ_app):
    app, root = occ_app
    body = await _rpc(app, "oumv/applyEdit", {
        "path": "service.py",
        "replacement": "def compute():\n    return 9\n",
    })
    err = body["error"]
    assert err["code"] == -32011
    assert "expectedVersion" in err["message"]
    # Blind writes never touch the file
    with open(root / "service.py", encoding="utf-8") as f:
        assert f.read() == "def compute():\n    return 1\n"


@pytest.mark.asyncio
async def test_scoped_edit_without_mode_is_refused(occ_app):
    """P0: mode defaulted to replace, so a symbol edit wrote the fragment as the file."""
    app, root = occ_app
    original = (root / "service.py").read_text(encoding="utf-8")
    version = _sha256_of(root / "service.py")
    for extra in ({}, {"mode": "replace"}):
        body = await _rpc(app, "oumv/applyEdit", {
            "path": "service.py",
            "symbol": "compute",
            "replacement": "def compute():\n    return 2\n",
            "expectedVersion": version,
            **extra,
        })
        err = body["error"]
        assert err["code"] == -32602
        assert err["data"]["reason"] == "mode_required_with_symbol"
    # hunks and renameTo are ignored by replace for the same reason.
    body = await _rpc(app, "oumv/applyEdit", {
        "path": "service.py",
        "hunks": [{"target": "return 1", "replacement": "return 2"}],
        "expectedVersion": version,
    })
    assert body["error"]["data"]["reason"] == "mode_required_with_hunks"
    body = await _rpc(app, "oumv/applyEdit", {
        "path": "service.py",
        "renameTo": "renamed.py",
        "expectedVersion": version,
    })
    assert body["error"]["data"]["reason"] == "mode_required_with_rename_to"
    assert (root / "service.py").read_text(encoding="utf-8") == original


@pytest.mark.asyncio
async def test_preview_scoped_edit_without_mode_is_refused(occ_app):
    app, root = occ_app
    body = await _rpc(app, "oumv/previewEdit", {
        "path": "service.py",
        "symbol": "compute",
        "replacement": "def compute():\n    return 2\n",
        "expectedVersion": _sha256_of(root / "service.py"),
    })
    err = body["error"]
    assert err["code"] == -32602
    assert err["data"]["reason"] == "mode_required_with_symbol"


@pytest.mark.asyncio
async def test_uncheckable_extension_reports_skipped(occ_app):
    app, root = occ_app
    body = await _rpc(app, "oumv/applyEdit", {
        "path": "notes.txt",
        "replacement": "updated text\n",
        "expectedVersion": _sha256_of(root / "notes.txt"),
    })
    result = body["result"]
    assert result["status"] == "APPLIED"
    # Honest reporting: no checker for .txt — never imply validation
    assert result["syntaxCheck"]["status"] == "skipped"


@pytest.mark.asyncio
async def test_apply_edit_create_mode(tmp_path):
    """mode=create writes a new file, never overwrites, and forbids expectedVersion."""
    app = FastAPI()
    mounted = mount_tokensafe(app, auto_discover=False)
    mounted.runtime.discovery._project_root = str(tmp_path)  # noqa: SLF001 - test wiring

    async def call(params):
        return await _rpc(app, "oumv/applyEdit", params)

    created = await call({"path": "pkg/new_file.py", "replacement": "def value():\n    return 1\n", "mode": "create"})
    assert not created.get("error")
    assert created["result"]["created"] is True
    assert (tmp_path / "pkg" / "new_file.py").exists()

    conflict = await call({"path": "pkg/new_file.py", "replacement": "x = 1\n", "mode": "create"})
    assert conflict["error"]["code"] == -32001
    assert conflict["error"]["data"]["reason"] == "file_exists"

    forbidden = await call(
        {
            "path": "pkg/other.py",
            "replacement": "x = 1\n",
            "mode": "create",
            "expectedVersion": "sha256:" + "0" * 64,
        }
    )
    assert forbidden["error"]["code"] == -32011

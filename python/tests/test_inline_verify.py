"""Wire 1.7.0: applyEdit inline verify and the actionable -32009 patch hints.

Covers the canonical contract implemented by the Go runtime:
* `applyEdit.verify` runs the same object as `oumv/verify` after a successful
  single-file edit and answers exactly one of `verify` / `verifyError`;
* a failed or unavailable probe never rolls the written edit back;
* a batch (`edits`) that also carries `verify` is refused with -32011
  `reason="verify_not_batchable"` before any byte is written;
* `-32009` patch-hunk misses carry `occurrences` (target found outside the
  window) or `nearest` (resembling lines) plus `suggestedWindow`;
* the handshake serves 1.8.0 and advertises `mutate.inlineVerify` only when
  applyEdit is registered.
"""

import hashlib

import httpx
import pytest
from fastapi import FastAPI

from tokensafe_python.adapters.fastapi import mount_tokensafe


def _version(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _app(tmp_path):
    """A FastAPI app with a real GET route the verify probe can dispatch to."""
    app = FastAPI()

    @app.get("/api/v1/orders")
    def list_orders():
        return {"orders": []}

    mount_tokensafe(app, auto_discover=False, project_root=str(tmp_path))
    return app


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
        assert resp.status_code == 200, resp.text
        return resp.json()


# ---------------------------------------------------------------------------
# Handshake (wire 1.7.0)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_handshake_serves_1_11_0_and_advertises_inline_verify(tmp_path):
    app = _app(tmp_path)

    body = await _rpc(app, "oumv/handshake", {"protocolVersion": "1.11.0"})
    result = body["result"]
    assert result["protocolVersion"] == "1.11.0"
    assert result["runtimeInfo"]["workspaceRoot"]
    assert result["capabilities"]["mutate"]["inlineVerify"] is True

    # Every earlier MINOR of MAJOR 1 stays accepted.
    older = await _rpc(app, "oumv/handshake", {"protocolVersion": "1.6.0"})
    assert not older.get("error"), older
    assert older["result"]["protocolVersion"] == "1.11.0"

    # A MINOR this runtime does not implement is still -32006.
    newer = await _rpc(app, "oumv/handshake", {"protocolVersion": "1.12.0"})
    assert newer["error"]["code"] == -32006


@pytest.mark.asyncio
async def test_read_only_does_not_advertise_inline_verify(tmp_path):
    app = FastAPI()
    mount_tokensafe(app, auto_discover=False, project_root=str(tmp_path), read_only=True)

    body = await _rpc(app, "oumv/handshake", {"protocolVersion": "1.11.0"})
    capabilities = body["result"]["capabilities"]
    assert capabilities["readOnly"] is True
    assert "mutate" not in capabilities


# ---------------------------------------------------------------------------
# Inline verify on a successful edit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_inline_verify_reports_passed_beside_applied_edit(tmp_path):
    app = _app(tmp_path)

    body = await _rpc(
        app,
        "oumv/applyEdit",
        {
            "path": "created_by_inline_verify.py",
            "mode": "create",
            "replacement": "value = 42\n",
            "verify": {"target": "GET /api/v1/orders"},
        },
    )
    result = body["result"]
    assert result["status"] == "APPLIED"
    assert result["created"] is True
    assert "verifyError" not in result
    assert result["verify"]["status"] == "passed"
    # The edit is real: bytes are on disk under the returned OCC version.
    written = (tmp_path / "created_by_inline_verify.py").read_text(encoding="utf-8")
    assert written == "value = 42\n"
    assert result["newVersion"] == _version(b"value = 42\n")


@pytest.mark.asyncio
async def test_verify_dispatch_error_never_rolls_back_the_edit(tmp_path):
    app = _app(tmp_path)
    source = tmp_path / "service.py"
    source.write_text("def compute():\n    return 1\n", encoding="utf-8")
    before = source.read_bytes()
    replacement = "def compute():\n    return 2\n"

    body = await _rpc(
        app,
        "oumv/applyEdit",
        {
            "path": "service.py",
            "replacement": replacement,
            "expectedVersion": _version(before),
            # An unsupported sandbox mode makes the dispatch itself fail (-32006).
            "verify": {"sandbox": {"mode": "snapshot"}},
        },
    )
    result = body["result"]
    assert result["status"] == "APPLIED"
    assert "verify" not in result
    assert result["verifyError"]["code"] == -32006
    assert "UNSUPPORTED_CAPABILITY" in result["verifyError"]["message"]
    # No rollback: the new bytes stay written and the reported version matches.
    assert source.read_text(encoding="utf-8") == replacement
    assert result["newVersion"] == _version(replacement.encode("utf-8"))


@pytest.mark.asyncio
async def test_verify_without_probe_target_is_a_dispatch_error(tmp_path):
    app = _app(tmp_path)

    body = await _rpc(
        app,
        "oumv/applyEdit",
        {
            "path": "probe_missing_target.py",
            "mode": "create",
            "replacement": "value = 1\n",
            "verify": {},
        },
    )
    result = body["result"]
    assert result["status"] == "APPLIED"
    assert result["verifyError"]["code"] == -32602
    assert (tmp_path / "probe_missing_target.py").exists()


@pytest.mark.asyncio
async def test_batch_with_verify_is_refused_before_any_write(tmp_path):
    """Wire 1.7.0: a batch carrying `verify` is -32011 and writes nothing."""
    app = _app(tmp_path)
    existing = tmp_path / "batch_existing.py"
    original = "value = 0\n"
    existing.write_text(original, encoding="utf-8")

    body = await _rpc(
        app,
        "oumv/applyEdit",
        {
            "edits": [
                {"path": "batch_a.py", "mode": "create", "replacement": "a = 1\n"},
                {
                    "path": "batch_existing.py",
                    "replacement": "value = 1\n",
                    "expectedVersion": _version(original.encode("utf-8")),
                },
            ],
            "verify": {"target": "GET /api/v1/orders"},
        },
    )
    error = body["error"]
    assert error["code"] == -32011
    assert error["data"]["reason"] == "verify_not_batchable"
    # Refused before the batch executes: no file created, no existing file changed.
    assert not (tmp_path / "batch_a.py").exists()
    assert existing.read_text(encoding="utf-8") == original


# ---------------------------------------------------------------------------
# -32009 patch-hunk miss data (wire 1.7.0)
# ---------------------------------------------------------------------------

NEAREST_SOURCE = (
    "import os\n"
    "\n"
    "\n"
    "def compute_total(rows):\n"
    "    return sum(rows)\n"
    "\n"
    "\n"
    "def other():\n"
    "    return 0\n"
)

REPEATED_SOURCE = "x = 1\ny = 2\nx = 1\nz = 3\nx = 1\n"


@pytest.mark.asyncio
async def test_patch_miss_reports_nearest_lines_and_window(tmp_path):
    app = _app(tmp_path)
    target_path = tmp_path / "calc.py"
    target_path.write_text(NEAREST_SOURCE, encoding="utf-8")

    body = await _rpc(
        app,
        "oumv/applyEdit",
        {
            "path": "calc.py",
            "mode": "patch",
            "expectedVersion": _version(NEAREST_SOURCE.encode("utf-8")),
            "hunks": [
                {
                    "target": "def compute_total(items):\n    return sum(items)",
                    "replacement": "x = 1",
                }
            ],
        },
    )
    error = body["error"]
    assert error["code"] == -32009
    assert error["data"]["reason"] == "target_not_found"
    assert "occurrences" not in error["data"]
    nearest = error["data"]["nearest"]
    assert nearest, error["data"]
    assert nearest[0]["line"] == 4
    assert "compute_total(rows)" in nearest[0]["text"]
    window = error["data"]["suggestedWindow"]
    assert window["startLine"] <= 4 <= window["endLine"]
    # A rejected hunk never writes bytes.
    assert target_path.read_text(encoding="utf-8") == NEAREST_SOURCE


@pytest.mark.asyncio
async def test_patch_window_miss_reports_file_occurrences(tmp_path):
    app = _app(tmp_path)
    target_path = tmp_path / "repeated.py"
    target_path.write_text(REPEATED_SOURCE, encoding="utf-8")

    body = await _rpc(
        app,
        "oumv/applyEdit",
        {
            "path": "repeated.py",
            "mode": "patch",
            "expectedVersion": _version(REPEATED_SOURCE.encode("utf-8")),
            "hunks": [
                {
                    "target": "x = 1",
                    "replacement": "x = 9",
                    "startLine": 4,
                    "endLine": 4,
                }
            ],
        },
    )
    error = body["error"]
    assert error["code"] == -32009
    assert error["data"]["reason"] == "target_not_found"
    assert "nearest" not in error["data"]
    occurrences = error["data"]["occurrences"]
    assert [entry["line"] for entry in occurrences] == [1, 3, 5]
    assert all(entry["text"] == "x = 1" for entry in occurrences)
    # The suggested window brackets the first real occurrence.
    assert error["data"]["suggestedWindow"] == {"startLine": 1, "endLine": 3}
    assert target_path.read_text(encoding="utf-8") == REPEATED_SOURCE


@pytest.mark.asyncio
async def test_patch_window_miss_relocates_a_unique_target(tmp_path):
    """A mis-measured window on a unique target applies at the real line.

    The move is reported in `relocated` instead of burning a -32009 round trip
    (order-stock-validator: three -32009 in a row on the same hunk).
    """
    app = _app(tmp_path)
    source = "a = 1\nb = 2\nc = 3\n"
    target_path = tmp_path / "unique.py"
    target_path.write_text(source, encoding="utf-8")

    body = await _rpc(
        app,
        "oumv/applyEdit",
        {
            "path": "unique.py",
            "mode": "patch",
            "expectedVersion": _version(source.encode("utf-8")),
            "hunks": [
                {"target": "c = 3", "replacement": "c = 4", "startLine": 1, "endLine": 1}
            ],
        },
    )
    result = body["result"]
    assert result["status"] == "APPLIED"
    assert result["relocated"] == [
        {"hunk": 0, "declaredStart": 1, "declaredEnd": 1, "actualLine": 3}
    ]
    assert target_path.read_text(encoding="utf-8") == "a = 1\nb = 2\nc = 4\n"

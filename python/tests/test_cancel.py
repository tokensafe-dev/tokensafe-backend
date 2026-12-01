"""§3 (wire 1.6.0) cancellation: a real in-flight request is interrupted.

The Python runtime used to answer a canned `cancelled: false` while advertising
`sessions.cancel`. These tests pin the contract: an async build is terminated by
`oumv/cancel` and its own request answers -32008 reason="cancelled"; a finished or
unknown requestId stays a result.
"""

import asyncio

import pytest

from tokensafe_python.core.runtime import OUMVRuntime


async def _rpc(runtime, method, params=None):
    return await runtime.rpc.handle_payload(
        {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    )


async def _session(runtime):
    body = await _rpc(runtime, "oumv/handshake")
    return body["result"]["sessionId"]


@pytest.mark.asyncio
async def test_cancel_stops_an_in_flight_build(tmp_path):
    runtime = OUMVRuntime(project_root=str(tmp_path))
    runtime.build_command = "sleep 5"
    session_id = await _session(runtime)

    pending = asyncio.create_task(
        _rpc(runtime, "oumv/build", {"sessionId": session_id, "requestId": "op-1"})
    )
    await asyncio.sleep(0.2)

    cancel = await _rpc(
        runtime, "oumv/cancel", {"sessionId": session_id, "requestId": "op-1"}
    )
    assert cancel["result"] == {"cancelled": True, "requestId": "op-1"}

    built = await pending
    assert built["error"]["code"] == -32008
    assert built["error"]["data"]["reason"] == "cancelled"


@pytest.mark.asyncio
async def test_unknown_and_finished_request_ids_are_results(tmp_path):
    runtime = OUMVRuntime(project_root=str(tmp_path))
    runtime.build_command = "true"
    session_id = await _session(runtime)

    unknown = await _rpc(
        runtime, "oumv/cancel", {"sessionId": session_id, "requestId": "never-started"}
    )
    assert unknown["result"] == {"cancelled": False, "requestId": "never-started"}

    built = await _rpc(
        runtime, "oumv/build", {"sessionId": session_id, "requestId": "op-done"}
    )
    assert built["result"]["status"] == "passed"

    late = await _rpc(
        runtime, "oumv/cancel", {"sessionId": session_id, "requestId": "op-done"}
    )
    assert late["result"] == {"cancelled": False, "requestId": "op-done", "finished": True}


@pytest.mark.asyncio
async def test_target_last_and_missing_id(tmp_path):
    runtime = OUMVRuntime(project_root=str(tmp_path))
    runtime.build_command = "true"
    session_id = await _session(runtime)

    last = await _rpc(runtime, "oumv/cancel", {"sessionId": session_id, "target": "last"})
    assert last["result"] == {"cancelled": False, "finished": True}

    missing = await _rpc(runtime, "oumv/cancel", {"sessionId": session_id})
    assert missing["error"]["code"] == -32011
    assert missing["error"]["data"]["reason"] == "request_id_required"

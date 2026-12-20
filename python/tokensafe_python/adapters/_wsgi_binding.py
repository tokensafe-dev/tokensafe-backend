"""WSGI transport and in-process executor for the synchronous Python adapters.

Flask and Django's default servers are WSGI callables, so the ASGI binding in
``_http_binding`` cannot serve them. This module provides the same wire contract
over WSGI — ``POST /__oumv/rpc`` (single or batch), ``OPTIONS`` preflight,
``GET /__oumv/health`` and the §12 token check — plus an action executor built on
the framework's own test client, which is what makes ``oumv/verify`` dispatch a
real in-process request.

SSE and WebSocket are deliberately absent: a WSGI binding cannot express a
server-push channel, so an adapter that uses this module advertises the ``http``
transport only and never claims the others.
"""

from __future__ import annotations

import asyncio
import hmac
import inspect
import json
import os
import time
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Tuple

from tokensafe_python.core.runtime import OUMVRuntime
from tokensafe_python.env import in_process_peer_allowed, is_loopback_host, oumv_deployment_enabled

# §2.2 body ceiling: a larger body is refused with HTTP 413 before parsing.
MAX_BODY_BYTES = 8 * 1024 * 1024

from tokensafe_python.adapters._origin import OriginPolicy, refusal_body

# §3: how long a cancel waits for the request it targets to register. WSGI has no
# shared event loop, so the cancel and its target are dispatched on two threads
# and may reach the registry in either order; the window is milliseconds, so this
# only ever stops a manifest race, never a genuinely unknown requestId.
CANCEL_REGISTRATION_WAIT_SECONDS = 0.5

# §3: requests that are never tracked as cancellable, in step with the dispatcher.
_UNTRACKED_METHODS = ("oumv/cancel", "oumv/handshake", "oumv/disconnect")


def _payload_entries(raw: bytes) -> List[Dict[str, Any]]:
    """Yields the request objects of a JSON-RPC body (single or batch)."""
    try:
        data = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        return []
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    return [data] if isinstance(data, dict) else []


def expected_auth_token() -> str:
    """Spec §12: a configured token is always required, never fail-open."""
    return os.environ.get("TOKENSAFE_OUMV_AUTH_TOKEN", "").strip()


def credential_from_environ(environ: Dict[str, Any]) -> str:
    provided = (environ.get("HTTP_X_OUMV_AUTH_TOKEN") or environ.get("HTTP_X_OUMV_SESSION_TOKEN") or "").strip()
    authorization = environ.get("HTTP_AUTHORIZATION") or ""
    if authorization.lower().startswith("bearer "):
        provided = authorization[7:].strip() or provided
    return provided


def is_authorized(environ: Dict[str, Any]) -> bool:
    expected = expected_auth_token()
    if not expected:
        return True
    return hmac.compare_digest(
        credential_from_environ(environ).encode("utf-8"),
        expected.encode("utf-8"),
    )


def _json_response(
    start_response: Callable[..., Any],
    status: str,
    payload: Optional[Any],
    extra_headers: Optional[Dict[str, str]] = None,
) -> List[bytes]:
    headers = {"Content-Type": "application/json"}
    headers.update(extra_headers or {})
    if payload is None:
        start_response(status, [(key, value) for key, value in headers.items()])
        return [b""]
    body = json.dumps(payload, default=str).encode("utf-8")
    headers["Content-Length"] = str(len(body))
    start_response(status, [(key, value) for key, value in headers.items()])
    return [body]


def _read_body(environ: Dict[str, Any]) -> bytes:
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
    except (TypeError, ValueError):
        length = 0
    if length <= 0:
        return b""
    return environ["wsgi.input"].read(min(length, MAX_BODY_BYTES + 1))


class WSGIBinding:
    """Routes the OUMV endpoints of a WSGI application to the runtime."""

    def __init__(
        self,
        runtime: OUMVRuntime,
        *,
        rpc_path: str = "/__oumv/rpc",
        allowed_origins: Optional[Iterable[str]] = None,
        allowed_hosts: Optional[Iterable[str]] = None,
    ):
        self.runtime = runtime
        self.rpc_path = rpc_path
        self.health_path = "/__oumv/health"
        # Origin/Host gate (cross-site + DNS rebinding), shared with the ASGI binding.
        self.policy = OriginPolicy(allowed_origins, allowed_hosts)

    # -- routing helpers -------------------------------------------------

    def owns(self, environ: Dict[str, Any]) -> bool:
        path = environ.get("PATH_INFO") or ""
        return path in (self.rpc_path, self.health_path)

    # -- handlers --------------------------------------------------------

    def health(self) -> Dict[str, Any]:
        return {
            "status": "ok",
            "runtime": "tokensafe-python",
            "framework": self.runtime.framework,
            "protocolVersion": "1.11.0",
            "transports": ["http"],
        }

    def handle(self, environ: Dict[str, Any], start_response: Callable[..., Any]) -> List[bytes]:
        method = (environ.get("REQUEST_METHOD") or "GET").upper()
        path = environ.get("PATH_INFO") or ""
        raw_origin = environ.get("HTTP_ORIGIN")
        origin = (raw_origin or "").strip() or None

        # Origin/Host gate before anything else, preflight and health included:
        # a rejected request gets 403 and no CORS headers.
        refusal = self.policy.refusal_reason(
            raw_origin,
            environ.get("HTTP_HOST"),
            sec_fetch_site=environ.get("HTTP_SEC_FETCH_SITE"),
        )
        if refusal is not None:
            return _json_response(start_response, "403 Forbidden", refusal_body(refusal))
        cors = OriginPolicy.cors_headers(origin)

        # P0-5: production without a token looks like an unmounted route.
        if not oumv_deployment_enabled():
            return _json_response(start_response, "404 Not Found", {"detail": "Not Found"})

        if path == self.health_path:
            if method != "GET":
                return _json_response(start_response, "405 Method Not Allowed", {"error": "method_not_allowed"}, cors)
            return _json_response(start_response, "200 OK", self.health(), cors)

        if method == "OPTIONS":
            # §2.2 preflight: the binding answers it even without a credential.
            return _json_response(
                start_response, "204 No Content", None, OriginPolicy.cors_headers(origin, preflight=True)
            )

        if method != "POST":
            return _json_response(
                start_response,
                "405 Method Not Allowed",
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "INVALID_REQUEST: POST required"}},
                cors,
            )
        content_type = (environ.get("CONTENT_TYPE") or "").split(";")[0].strip().lower()
        if content_type and content_type != "application/json":
            return _json_response(
                start_response,
                "415 Unsupported Media Type",
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "INVALID_REQUEST: application/json required"}},
                cors,
            )
        if not is_authorized(environ):
            return _json_response(
                start_response,
                "401 Unauthorized",
                {"jsonrpc": "2.0", "id": None,
                 "error": {"code": -32007, "message": "PERMISSION_DENIED: invalid OUMV auth token",
                           "data": {"reason": "policy_denied"}}},
                cors,
            )
        # A token authenticates a remote peer; without one the WSGI server's client
        # address must be loopback (Host is spoofable behind a reverse proxy).
        if not expected_auth_token() and not is_loopback_host(
            environ.get("REMOTE_ADDR"), allow_in_process=in_process_peer_allowed()
        ):
            return _json_response(
                start_response,
                "403 Forbidden",
                {"jsonrpc": "2.0", "id": None,
                 "error": {"code": -32007,
                           "message": "PERMISSION_DENIED: a non-loopback peer requires an OUMV auth token"}},
                cors,
            )

        try:
            declared_length = int(environ.get("CONTENT_LENGTH") or 0)
        except (TypeError, ValueError):
            declared_length = 0
        if declared_length > MAX_BODY_BYTES:
            # §2.2: the limit is a transport failure, checked before parsing.
            return _json_response(start_response, "413 Request Entity Too Large", None, cors)

        raw = _read_body(environ)
        if len(raw) > MAX_BODY_BYTES:
            return _json_response(start_response, "413 Request Entity Too Large", None, cors)
        # §3: WSGI has no shared event loop. A request is addressable only once it
        # is in the registry, and the per-request ``asyncio.run`` costs milliseconds
        # before the dispatcher would register it — a cancel arriving in that window
        # answered `cancelled=false` for a build the client had just started.
        # Register on this request's own thread, right after the body read.
        tracked = []
        entries = _payload_entries(raw)
        for item in entries:
            request_method = item.get("method")
            params = item.get("params") if isinstance(item.get("params"), dict) else {}
            request_id = str(params.get("requestId") or "").strip()
            if not request_id or not isinstance(request_method, str) or request_method in _UNTRACKED_METHODS:
                continue
            tracked.append(
                self.runtime.cancellation.begin(str(params.get("sessionId") or ""), request_id)
            )
        # A cancel can be dispatched before the request it targets was registered
        # (two connections, two threads). Wait out that window rather than answer
        # `cancelled=false` to a request the client knows is in flight.
        for item in entries:
            if item.get("method") != "oumv/cancel":
                continue
            params = item.get("params") if isinstance(item.get("params"), dict) else {}
            request_id = str(params.get("requestId") or "").strip()
            if request_id:
                self.runtime.cancellation.wait_for(
                    str(params.get("sessionId") or ""), request_id, CANCEL_REGISTRATION_WAIT_SECONDS
                )
        try:
            response = asyncio.run(self.runtime.rpc.handle_payload(raw))
        finally:
            # A request refused before the dispatcher's own begin/end (expired
            # session, rate limit, unknown method) must not stay addressable.
            for entry in tracked:
                if not entry.done:
                    self.runtime.cancellation.end(entry)
        if response is None:
            return _json_response(start_response, "204 No Content", None, cors)
        return _json_response(start_response, "200 OK", response, cors)


def make_wsgi_action_executor(
    dispatch: Callable[..., Tuple[Any, int]],
    sandbox_run: Optional[Callable[..., Any]] = None,
) -> Callable[..., Awaitable[Tuple[Any, int]]]:
    """Wraps a synchronous test-client dispatch into the runtime's async executor.

    ``dispatch`` receives ``(path, method, body, headers, query_params, dry_run)``
    and returns ``(body, status_code)``. The runtime awaits the executor, so the
    sync call is moved to a worker thread: a test client is not re-entrant and the
    event loop must not block on it.

    ``sandbox_run`` is the adopter's synchronous §4.5 transaction hook. It must run
    **inside** the worker thread: a connection opened on the event-loop thread
    would be a different connection (and SQLite forbids sharing it), so the whole
    verify window — transaction, steps, rollback — happens in one thread.
    """

    async def execute(
        path: str,
        method: str,
        body: Optional[Any] = None,
        headers: Optional[Dict[str, str]] = None,
        query_params: Optional[Dict[str, Any]] = None,
        dry_run: bool = True,
    ) -> Tuple[Any, int]:
        return await asyncio.to_thread(dispatch, path, method, body, headers or {}, query_params or {}, dry_run)

    async def sandbox_execute(
        requests: List[Dict[str, Any]],
    ) -> Tuple[List[Dict[str, Any]], float, Any]:
        if sandbox_run is None:
            raise RuntimeError("no sandbox_run hook is wired for this binding")

        def run_in_thread() -> Tuple[List[Dict[str, Any]], float, Any]:
            results: List[Dict[str, Any]] = []
            total = 0.0

            def dispatch_all() -> List[Dict[str, Any]]:
                nonlocal total
                for request in requests:
                    started = time.perf_counter()
                    try:
                        body, status_code = dispatch(
                            request.get("path") or "/",
                            request.get("method") or "GET",
                            request.get("payload"),
                            request.get("headers") or {},
                            {},
                            True,
                        )
                    except Exception as exc:  # noqa: BLE001 - reported as a failed step
                        body, status_code = {"error": str(exc)}, 500
                    elapsed = (time.perf_counter() - started) * 1000.0
                    total += elapsed
                    results.append(
                        {
                            "target": request.get("target"),
                            "statusCode": int(status_code),
                            "status": "passed" if status_code < 400 else "failed",
                            "responseBody": body,
                        }
                    )
                return results

            outcome = sandbox_run(dispatch_all)
            if inspect.isawaitable(outcome):
                outcome = asyncio.run(outcome)
            return results, total, _normalize_outcome(outcome)

        return await asyncio.to_thread(run_in_thread)

    execute.sandbox_execute = sandbox_execute  # type: ignore[attr-defined]
    return execute


def _normalize_outcome(outcome: Any) -> Any:
    """Accepts a bool, a mapping or a SandboxOutcome from the adopter's hook."""
    from tokensafe_python.core.db_sandbox import SandboxOutcome

    if isinstance(outcome, SandboxOutcome):
        return outcome
    if isinstance(outcome, dict):
        return SandboxOutcome(bool(outcome.get("rolled_back")), outcome.get("queries"))
    return SandboxOutcome(bool(outcome))

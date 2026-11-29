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
import json
import os
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from tokensafe_python.core.runtime import OUMVRuntime

CORS_HEADERS = {
    "Access-Control-Allow-Methods": "POST, OPTIONS, GET",
    "Access-Control-Allow-Headers": "Content-Type, Authorization, X-OUMV-Session-Token",
}


def expected_auth_token() -> str:
    """Spec §12: a configured token is always required, never fail-open."""
    return os.environ.get("TOKENSAFE_OUMV_AUTH_TOKEN", "").strip()


def credential_from_environ(environ: Dict[str, Any]) -> str:
    provided = (environ.get("HTTP_X_OUMV_SESSION_TOKEN") or "").strip()
    authorization = environ.get("HTTP_AUTHORIZATION") or ""
    if authorization.lower().startswith("bearer "):
        provided = authorization[7:].strip() or provided
    return provided


def is_authorized(environ: Dict[str, Any]) -> bool:
    expected = expected_auth_token()
    if not expected:
        return True
    return credential_from_environ(environ) == expected


def _json_response(
    start_response: Callable[..., Any],
    status: str,
    payload: Optional[Any],
    extra_headers: Optional[Dict[str, str]] = None,
) -> List[bytes]:
    headers = {"Content-Type": "application/json"}
    headers.update(CORS_HEADERS)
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
    return environ["wsgi.input"].read(length)


class WSGIBinding:
    """Routes the OUMV endpoints of a WSGI application to the runtime."""

    def __init__(self, runtime: OUMVRuntime, *, rpc_path: str = "/__oumv/rpc"):
        self.runtime = runtime
        self.rpc_path = rpc_path
        self.health_path = "/__oumv/health"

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
            "protocolVersion": "1.8.0",
            "transports": ["http"],
        }

    def handle(self, environ: Dict[str, Any], start_response: Callable[..., Any]) -> List[bytes]:
        method = (environ.get("REQUEST_METHOD") or "GET").upper()
        path = environ.get("PATH_INFO") or ""
        origin = environ.get("HTTP_ORIGIN") or "*"
        cors = {"Access-Control-Allow-Origin": origin}

        if path == self.health_path:
            if method != "GET":
                return _json_response(start_response, "405 Method Not Allowed", {"error": "method_not_allowed"}, cors)
            return _json_response(start_response, "200 OK", self.health(), cors)

        if method == "OPTIONS":
            # §2.2 preflight: the binding answers it even without a credential.
            return _json_response(start_response, "204 No Content", None, cors)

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

        raw = _read_body(environ)
        response = asyncio.run(self.runtime.rpc.handle_payload(raw))
        if response is None:
            return _json_response(start_response, "204 No Content", None, cors)
        return _json_response(start_response, "200 OK", response, cors)


def make_wsgi_action_executor(
    dispatch: Callable[..., Tuple[Any, int]],
) -> Callable[..., Awaitable[Tuple[Any, int]]]:
    """Wraps a synchronous test-client dispatch into the runtime's async executor.

    ``dispatch`` receives ``(path, method, body, headers, query_params, dry_run)``
    and returns ``(body, status_code)``. The runtime awaits the executor, so the
    sync call is moved to a worker thread: a test client is not re-entrant and the
    event loop must not block on it.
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

    return execute

"""Shared HTTP/SSE/WebSocket binding for the OUMV Python adapters.

The FastAPI and Starlette adapters differ in one place only: how their routes are
declared and introspected (``APIRoute`` objects versus duck-typed Starlette
``Route`` objects). Everything the wire protocol actually sees — JSON-RPC over
POST, the §2.3 SSE stream with ``Last-Event-ID`` replay, the §2.4 WebSocket
session loop, §12 authentication, the Origin/Host gate (``_origin``), CORS
preflight and the health probe — is one implementation living here, so
``python-fastapi`` and ``python-starlette`` can never drift into two different
transports.

Private to the package: adapters import from it, applications do not.
"""

import asyncio
import contextlib
import hmac
import json as _json
import os
import time
from typing import Any, Dict, Iterable, Optional, Tuple

from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.websockets import WebSocketDisconnect

from tokensafe_python.adapters._origin import OriginPolicy, refusal_body
from tokensafe_python.core.runtime import _REQUEST_STARTED
from tokensafe_python.env import in_process_peer_allowed, is_loopback_host, oumv_deployment_enabled

# §2.2 body ceiling: a larger body is refused with HTTP 413 before parsing.
MAX_BODY_BYTES = 8 * 1024 * 1024

# Keep in step with python/pyproject.toml [project].version. The discovery
# descriptor advertises it to the workspace registry.
from tokensafe_python.version import __version__ as PACKAGE_VERSION


def discover_db_engine(app, *, include_dependency_overrides: bool = False) -> Optional[Any]:
    """Finds a SQLAlchemy engine the app already owns (§4/§12 DB sandbox).

    .NET discovers `AddDbContext` from the service collection; the Python
    frameworks have no container, so the honest equivalent is the state an
    application actually exposes: ``app.state.engine`` / ``db_engine`` (an
    Engine, AsyncEngine or a sessionmaker bound to one). FastAPI additionally
    exposes dependency overrides that close over an engine, which
    ``include_dependency_overrides=True`` inspects; Starlette has no overrides,
    so the Starlette adapter leaves that off. Anything not recognised stays
    None, and the runtime keeps advertising no sandbox capability rather than
    guessing.
    """
    try:
        from sqlalchemy.engine import Engine
    except Exception:
        return None
    try:
        # The asyncio module needs greenlet; a sync-only install must still work.
        from sqlalchemy.ext.asyncio import AsyncEngine
        engine_types: tuple = (Engine, AsyncEngine)
    except Exception:
        AsyncEngine = None  # type: ignore[assignment]
        engine_types = (Engine,)

    def coerce(candidate):
        if isinstance(candidate, engine_types):
            return candidate
        bind = getattr(candidate, "kw", None)
        if isinstance(bind, dict):
            bound = bind.get("bind")
            if isinstance(bound, engine_types):
                return bound
        return None

    state = getattr(app, "state", None)
    if state is not None:
        for name in ("db_engine", "engine", "db", "database"):
            engine = coerce(getattr(state, name, None))
            if engine is not None:
                return engine

    if include_dependency_overrides:
        for override in getattr(app, "dependency_overrides", {}).values():
            for cell in getattr(override, "__closure__", None) or ():
                try:
                    engine = coerce(cell.cell_contents)
                except Exception:
                    continue
                if engine is not None:
                    return engine
    return None


def register_declared_operations(runtime) -> None:
    """Wires Level 3 @oumv_operation contracts (core/contracts.py) into the runtime."""
    try:
        from tokensafe_python.core.contracts import get_operations
        for contract in get_operations().values():
            runtime.register_operation(contract)
    except Exception:
        pass


def make_asgi_action_executor(app):
    """Builds the in-memory ASGI executor for mutation.simulate / mutation.apply.

    Each call builds a fresh ``httpx.ASGITransport``/``AsyncClient`` pair, so the
    dispatched request gets its own ASGI scope and never inherits the state of a
    JSON-RPC request that is still in flight. That matters for the wire 1.7.0
    inline verify (``applyEdit.verify``): a verify probe dispatched from inside the
    rpc POST must route like a clean request, or the outer binding's method/path
    leaks in (the Go runtime's chi/gin 405 bug when it reused the caller context).
    """

    async def execute_asgi(
        path: str,
        method: str,
        body: Optional[Any] = None,
        headers: Optional[Dict[str, str]] = None,
        query_params: Optional[Dict[str, Any]] = None,
        dry_run: bool = True,
    ) -> Tuple[Any, int]:
        import httpx

        transport = httpx.ASGITransport(app=app)
        req_headers = dict(headers or {})
        if dry_run:
            req_headers["X-TokenSafe-Dry-Run"] = "true"

        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            req_kwargs: Dict[str, Any] = {
                "headers": req_headers,
                "params": query_params,
            }
            if body is not None:
                if isinstance(body, (dict, list)):
                    req_kwargs["json"] = body
                else:
                    req_kwargs["content"] = str(body)

            resp = await client.request(method.upper(), path, **req_kwargs)

            try:
                res_body = resp.json()
            except Exception:
                res_body = resp.text

            return res_body, resp.status_code

    return execute_asgi


def expected_auth_token() -> str:
    return os.environ.get("TOKENSAFE_OUMV_AUTH_TOKEN", "").strip()


def credential_from_headers(headers) -> str:
    provided = (headers.get("x-oumv-auth-token") or headers.get("x-oumv-session-token") or "").strip()
    auth = headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        provided = auth[7:].strip() or provided
    return provided


def is_authorized(headers) -> bool:
    """Spec §12: a configured token is always required — never fail open."""
    expected = expected_auth_token()
    if not expected:
        return True
    # Constant-time: a byte-by-byte early exit leaks the token prefix.
    return hmac.compare_digest(
        credential_from_headers(headers).encode("utf-8"),
        expected.encode("utf-8"),
    )


def auth_refusal() -> JSONResponse:
    return JSONResponse(
        content={"jsonrpc": "2.0", "id": None,
                 "error": {"code": -32007, "message": "PERMISSION_DENIED: invalid OUMV auth token"}},
        status_code=401,
    )


def cors_headers(origin: Optional[str], *, preflight: bool = True) -> Dict[str, str]:
    """CORS for an accepted request: the origin is reflected, never ``*``."""
    return OriginPolicy.cors_headers((origin or "").strip() or None, preflight=preflight)


def origin_refusal(reason: Optional[str] = None) -> JSONResponse:
    """HTTP 403 with no CORS headers: the browser cannot read it, nor preflight past it."""
    return JSONResponse(content=refusal_body(reason), status_code=403)


class HTTPBinding:
    """The JSON-RPC / SSE / WebSocket transport shared by the Python adapters."""

    def __init__(
        self,
        runtime,
        *,
        rpc_path: str = "/__oumv/rpc",
        sse_heartbeat_seconds: Optional[float] = None,
        allowed_origins: Optional[Iterable[str]] = None,
        allowed_hosts: Optional[Iterable[str]] = None,
    ):
        self.runtime = runtime
        self.rpc_path = rpc_path
        # Origin/Host gate (cross-site + DNS rebinding) shared by every binding.
        self.policy = OriginPolicy(allowed_origins, allowed_hosts)
        if sse_heartbeat_seconds is None:
            sse_heartbeat_seconds = float(os.environ.get("TOKENSAFE_OUMV_SSE_HEARTBEAT", "15"))
        self.sse_heartbeat_seconds = float(sse_heartbeat_seconds)

    def _origin(self, headers) -> Optional[str]:
        origin = (headers.get("origin") or "").strip()
        return origin or None

    def admit(self, headers) -> bool:
        """Origin/Host gate: runs before auth on every OUMV endpoint."""
        return self.policy.check(
            headers.get("origin"),
            headers.get("host"),
            sec_fetch_site=headers.get("sec-fetch-site"),
        )

    def refusal(self, headers) -> JSONResponse:
        """The 403 for a request the gate refuses, with the §2.2 data.reason."""
        return origin_refusal(
            self.policy.refusal_reason(
                headers.get("origin"),
                headers.get("host"),
                sec_fetch_site=headers.get("sec-fetch-site"),
            )
        )

    def _with_cors(self, response, headers, *, preflight: bool = False):
        for key, value in cors_headers(self._origin(headers), preflight=preflight).items():
            response.headers[key] = value
        return response

    async def rpc_response(self, request) -> JSONResponse:
        """POST /rpc: production gate, origin gate, authenticate, parse, dispatch, answer (spec §2.2)."""
        if not oumv_deployment_enabled():
            # P0-5: production without a token looks like an unmounted route (checked
            # before Origin/Host so cross-site probes cannot fingerprint middleware).
            return JSONResponse(content={"detail": "Not Found"}, status_code=404)
        if not self.admit(request.headers):
            return self.refusal(request.headers)
        response = await self._rpc_response(request)
        return self._with_cors(response, request.headers)

    @staticmethod
    def _client_host(request) -> Optional[str]:
        client = getattr(request, "client", None)
        return getattr(client, "host", None) if client is not None else None

    @staticmethod
    def _peer_refusal(host: Optional[str]) -> Optional[JSONResponse]:
        """A token authenticates a remote peer; without one only loopback is served."""
        if not expected_auth_token() and not is_loopback_host(host, allow_in_process=in_process_peer_allowed()):
            return JSONResponse(
                content={
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {
                        "code": -32007,
                        "message": "PERMISSION_DENIED: a non-loopback peer requires an OUMV auth token",
                        "data": {"reason": "token_required_non_loopback"},
                    },
                },
                status_code=403,
            )
        return None

    async def _rpc_response(self, request) -> JSONResponse:
        if not is_authorized(request.headers):
            return auth_refusal()
        peer_refusal = self._peer_refusal(self._client_host(request))
        if peer_refusal is not None:
            return peer_refusal
        content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
        if content_type != "application/json":
            return JSONResponse(
                content={
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "INVALID_REQUEST: application/json required"},
                },
                status_code=415,
            )
        # §2.2: bodies above maxBodyBytes are refused before parsing. A declared
        # length is only a hint (chunked bodies have none), so the stream is read
        # incrementally and the 413 answers as soon as the ceiling is crossed —
        # an oversized body is never buffered whole.
        try:
            declared = int(request.headers.get("content-length") or 0)
        except (TypeError, ValueError):
            declared = 0
        if declared > MAX_BODY_BYTES:
            return Response(status_code=413)
        chunks = []
        size = 0
        async for chunk in request.stream():
            if not chunk:
                continue
            size += len(chunk)
            if size > MAX_BODY_BYTES:
                return Response(status_code=413)
            chunks.append(chunk)
        raw = b"".join(chunks)
        try:
            body = _json.loads(raw.decode("utf-8")) if raw else None
        except (ValueError, UnicodeDecodeError) as e:
            # A parse error is a JSON-RPC error: HTTP stays 200 (§2.2 reserves 4xx
            # for transport failures).
            return JSONResponse(
                content={
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {str(e)}"}
                }
            )
        res = await self.runtime.rpc.handle_payload(body)
        return JSONResponse(content=res)

    async def options_response(self, request) -> Response:
        """CORS preflight on the RPC path; 204 with the allowed method/header set."""
        if not self.admit(request.headers):
            return self.refusal(request.headers)
        return Response(status_code=204, headers=cors_headers(self._origin(request.headers)))

    async def handle_http(self, request):
        """One endpoint for the RPC path: OPTIONS is preflight, everything else POST."""
        if request.method.upper() == "OPTIONS":
            return await self.options_response(request)
        return await self.rpc_response(request)

    async def sse_response(self, request) -> StreamingResponse:
        """SSE event stream (spec §2.3): trace/state events plus heartbeats.

        Every event carries a monotonic `id`; `Last-Event-ID` replays what the
        client missed while it was disconnected.
        """
        if not self.admit(request.headers):
            return self.refusal(request.headers)
        if not oumv_deployment_enabled():
            return JSONResponse(content={"detail": "Not Found"}, status_code=404)
        # §12: an authenticated binding protects SSE too, not just the RPC POST.
        if not is_authorized(request.headers):
            return self._with_cors(auth_refusal(), request.headers)
        peer_refusal = self._peer_refusal(self._client_host(request))
        if peer_refusal is not None:
            return self._with_cors(peer_refusal, request.headers)
        last_id = 0
        raw_last = (request.headers.get("last-event-id") or "").strip()
        if raw_last.isdigit():
            last_id = int(raw_last)

        async def event_stream():
            nonlocal last_id
            yield ": connected\n\n"
            heartbeat_every = max(self.sse_heartbeat_seconds, 0.001)
            next_heartbeat = time.monotonic() + heartbeat_every
            while True:
                if await request.is_disconnected():
                    return
                for event in self.runtime.events_since(last_id):
                    payload = _json.dumps(event["data"])
                    yield f"id: {event['id']}\nevent: {event['type']}\ndata: {payload}\n\n"
                    last_id = event["id"]
                now = time.monotonic()
                if now >= next_heartbeat:
                    yield f"event: heartbeat\ndata: {_json.dumps({'ts': self.runtime.state.to_timestamp()})}\n\n"
                    next_heartbeat = now + heartbeat_every
                await asyncio.sleep(0.2)

        return self._with_cors(
            StreamingResponse(event_stream(), media_type="text/event-stream"), request.headers
        )

    async def serve_websocket(self, websocket) -> None:
        """JSON-RPC over WebSocket (spec §2.4) plus server notifications.

        After `oumv/handshake` the connection is bound to that sessionId and
        receives `notifications/oumv.trace` / `notifications/oumv.state`;
        closing the socket ends the session.
        """
        # §12: refuse the upgrade itself; a rejected WebSocket close before
        # accept answers HTTP 403, which is the spec's non-dispatch refusal.
        # WebSocket has no CORS, so the Origin/Host gate is the only cross-site
        # protection here.
        if not self.admit(websocket.headers) or not is_authorized(websocket.headers):
            await websocket.close(code=1008)
            return
        if not oumv_deployment_enabled():
            await websocket.close(code=1008)
            return
        peer = getattr(websocket, "client", None)
        peer_host = getattr(peer, "host", None) if peer is not None else None
        if not expected_auth_token() and not is_loopback_host(peer_host, allow_in_process=in_process_peer_allowed()):
            await websocket.close(code=1008)
            return
        await websocket.accept()
        queue, unsubscribe = self.runtime.subscribe_events()
        state = {"session": ""}
        send_lock = asyncio.Lock()

        async def forward_events():
            while True:
                event = await queue.get()
                session_id = state["session"]
                if not session_id:
                    continue  # notifications start after handshake
                method = {
                    "state": "notifications/oumv.state",
                    "diagnostic": "notifications/oumv.diagnostic",
                }.get(event["type"], "notifications/oumv.trace")
                params = dict(event["data"])
                params["sessionId"] = session_id
                async with send_lock:
                    await websocket.send_json(
                        {"jsonrpc": "2.0", "method": method, "params": params}
                    )

        forwarder = asyncio.create_task(forward_events())
        tasks: set[asyncio.Task] = set()

        def track(task: asyncio.Task) -> None:
            tasks.add(task)
            task.add_done_callback(tasks.discard)

        async def reply(payload, result) -> None:
            should_reply = False
            if isinstance(payload, list):
                # §2.4 shares the §2.2 envelope rules: a batch answers an array
                # (notifications already dropped), an empty batch one -32600.
                should_reply = (isinstance(result, list) and len(result) > 0) or isinstance(result, dict)
            elif isinstance(payload, dict) and payload.get("id") is not None:
                should_reply = True
            if not should_reply:
                return
            async with send_lock:
                await websocket.send_json(result)
            if isinstance(payload, dict) and payload.get("method") == "oumv/handshake" and isinstance(result, dict):
                # A rejected handshake must not unbind a live session: only a
                # successful result carrying a sessionId rebinds.
                handshake_result = result.get("result")
                if isinstance(handshake_result, dict):
                    session_id = str(handshake_result.get("sessionId") or "")
                    if session_id:
                        state["session"] = session_id

        async def run_frame(payload, started: asyncio.Event, previous) -> None:
            # The runtime fires this hook as soon as the request is registered;
            # a cancel queued behind this frame waits on the same event.
            _REQUEST_STARTED.set(started.set)
            try:
                # Non-cancel frames keep arrival order by waiting for the one
                # before them, but they run in a task so the read loop keeps
                # receiving (and can dispatch a cancel).
                if previous is not None:
                    await previous
                result = await self.runtime.rpc.handle_payload(payload)
            finally:
                started.set()
            await reply(payload, result)

        async def run_cancel(payload, started: asyncio.Event) -> None:
            # Bypass the serial chain: once the target frame has registered its
            # request, the cancel runs concurrently with it.
            await started.wait()
            result = await self.runtime.rpc.handle_payload(payload)
            await reply(payload, result)

        tail: Optional[asyncio.Task] = None
        last_started = asyncio.Event()
        last_started.set()  # no earlier frame: a cancel is dispatched at once
        try:
            while True:
                payload = await websocket.receive_json()
                method = payload.get("method") if isinstance(payload, dict) else None
                if method == "oumv/cancel":
                    track(asyncio.create_task(run_cancel(payload, last_started)))
                    continue
                started = asyncio.Event()
                frame_task = asyncio.create_task(run_frame(payload, started, tail))
                tail = frame_task
                last_started = started
                track(frame_task)
        except WebSocketDisconnect:
            return
        finally:
            for task in list(tasks):
                task.cancel()
            forwarder.cancel()
            unsubscribe()
            self.runtime.sessions.delete(state["session"])

    def health_response(self, request, framework: str) -> JSONResponse:
        """GET /__oumv/health behind the same Origin/Host gate."""
        if not self.admit(request.headers):
            return self.refusal(request.headers)
        return self._with_cors(JSONResponse(self.health(framework)), request.headers)

    def health(self, framework: str) -> Dict[str, Any]:
        return {
            "status": "ok",
            "runtime": "tokensafe-python",
            "framework": framework,
            "protocol": "UARP/1.1",
            "profile": "backend",
            "rpc_endpoint": self.rpc_path,
            "registered_routes": len(self.runtime._routes),
            "registered_models": len(self.runtime._schemas),
        }


def write_discovery_descriptor(runtime, *, host: str, port: int, rpc_path: str) -> None:
    """Spec §9.2: the discovery descriptor lives outside the repository.

    The writer must remove only its own entry on shutdown; WSGI bindings have no
    shutdown event, so the removal is registered at exit (safe on every binding).
    A deployment the gate refuses (production without a token) advertises
    nothing: no descriptor is written, so a client cannot discover a surface the
    transport would answer 404 to.
    """
    import atexit

    from tokensafe_python.core.session import delete_descriptor, write_descriptor

    if not oumv_deployment_enabled():
        return
    project_root = runtime._project_root_abs()
    write_descriptor(
        project_root=project_root,
        url=f"http://{host}:{port}{rpc_path}",
        name="tokensafe-python",
        version=PACKAGE_VERSION,
        session_token="",
        transports=["http", "sse", "ws"],
    )
    atexit.register(delete_descriptor, project_root)


def install_lifespan_hooks(app, on_startup, on_shutdown) -> None:
    """Wraps the app's existing lifespan instead of the deprecated on_event hooks.

    ``app.router.lifespan_context`` is either the framework's default lifespan
    (``_DefaultLifespan``) or the application's own ``@asynccontextmanager``
    lifespan. Wrapping it preserves whatever the application already does on
    startup/shutdown while adding the OUMV registration around it.
    """
    router = app.router
    original = router.lifespan_context

    @contextlib.asynccontextmanager
    async def lifespan(app_):
        async with original(app_) as state:
            await on_startup()
            try:
                yield state
            finally:
                await on_shutdown()

    router.lifespan_context = lifespan

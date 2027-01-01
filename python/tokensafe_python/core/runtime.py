from tokensafe_python.version import __version__
"""
Main OUMV / UARP runtime coordinator.
"""

import ast
import asyncio
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
import difflib
import shlex
import stat
import subprocess
import re
import signal
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Union
from tokensafe_python.core.causality import CausalityGraph
from tokensafe_python.env import build_command_allowed, project_build_command
from tokensafe_python.core.state import StateManager
from tokensafe_python.core.verify_expect import evaluate_expect
from tokensafe_python.core.db_sandbox import DBSandbox
from tokensafe_python.core.discovery import DiscoveryManager
from tokensafe_python.core.cancellation import CancellationRegistry
from tokensafe_python.core.session import (
    DEFAULT_RATE_WINDOW_SECONDS,
    SessionRegistry,
    acquire_lockfile,
    clamp_rate_limit,
    lock_path_for_file,
)
from tokensafe_python.protocol.errors import (
    OumvError,
    INVALID_PARAMS,
    CONFLICT_DETECTED,
    SYNTAX_ERROR,
    SECURITY_VIOLATION,
    PERMISSION_DENIED,
    RUNTIME_UNAVAILABLE,
    RESOURCE_NOT_FOUND,
    UNSUPPORTED_CAPABILITY,
    VALIDATION_FAILED,
    RATE_LIMITED,
    STALE_RESOURCE_VERSION,
    INTERNAL_ERROR,
)
from tokensafe_python.protocol.rpc import JSONRPCHandler
from tokensafe_python.protocol.types import (
    CausalityQueryResult,
    StateReadResult,
    StateDiffResult,
    MutationAction,
    MutationSimulateResult,
    MutationApplyResult,
    AssertionRule,
    VerificationAssertResult,
)


# Canonical §12 sensitive-path policy matching oumv/fixtures/sensitive-paths.json.
_SENSITIVE_ENV_ALLOWLIST = frozenset({".env.example", ".env.sample", ".env.template"})
_SENSITIVE_EXACT_BASENAMES = frozenset({
    ".npmrc",
    ".pypirc",
    ".netrc",
    "credentials.json",
    "service_account.json",
    "secrets.json",
    "secrets.yaml",
    "secrets.yml",
})
_SENSITIVE_KEY_PREFIXES = ("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519")
_SENSITIVE_EXTENSIONS = (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore")


def is_sensitive_path(path: str) -> bool:
    parts = [seg.lower() for seg in path.replace("\\", "/").split("/") if seg]
    if not parts:
        return False
    if ".git" in parts:
        return True
    for idx in range(len(parts) - 1):
        if parts[idx] == ".tokensafe" and parts[idx + 1] == "keys":
            return True
    base = parts[-1]
    if base.startswith(".env") and base not in _SENSITIVE_ENV_ALLOWLIST:
        return True
    if base in _SENSITIVE_EXACT_BASENAMES:
        return True
    if base.startswith(_SENSITIVE_KEY_PREFIXES):
        return True
    if base.endswith(_SENSITIVE_EXTENSIONS):
        return True
    return False


# §8.5 (revision v1.11): the writing surface of a read-only deployment. These methods
# are never registered when `read_only` is set — absence, not a -32007 refusal.
READ_ONLY_ABSENT_METHODS = frozenset({
    "oumv/mutate",
    "oumv/applyEdit",
    "oumv/previewEdit",
    "oumv/verify",
    "oumv/build",
    # Extended TokenSafe APIs that dispatch a live in-process request.
    "mutation.apply",
    "mutation.simulate",
})


# §3: a transport that keeps reading while a long request runs sets this hook in
# the dispatching task. It fires once the request is registered as in-flight,
# before its handler starts, so a concurrent oumv/cancel can reach it.
_REQUEST_STARTED: ContextVar[Optional[Callable[[], None]]] = ContextVar(
    "oumv_request_started", default=None
)


class OUMVRuntime:
    """Unified runtime coordinator implementing UARP protocol across Python backends."""

    def __init__(self, framework: str = "fastapi", db_engine: Optional[Any] = None,
                 db_sandbox_run: Optional[Callable] = None,
                 project_root: Optional[str] = None,
                 permissions: Optional[Dict[str, Any]] = None, read_only: bool = False,
                 transports: Optional[List[str]] = None):
        self.framework = framework
        # §2.3/§2.4: only the bindings this deployment actually mounts. The ASGI
        # adapters serve HTTP+SSE+WS; a WSGI adapter passes ["http"] and never claims
        # a server-push channel it cannot express.
        self.transports: List[str] = list(transports) if transports else ["http", "sse", "ws"]
        self.causality = CausalityGraph()
        self.state = StateManager()
        self.db_sandbox = DBSandbox(engine=db_engine, run=db_sandbox_run)
        self.discovery = DiscoveryManager(project_root=project_root)
        self.sessions = SessionRegistry()
        # §3 (wire 1.6.0): requestId -> in-flight entry, per session.
        self.cancellation = CancellationRegistry()
        self.rpc = JSONRPCHandler()
        self._start_monotonic = time.monotonic()

        self._routes: List[Dict[str, Any]] = []
        self._schemas: Dict[str, Any] = {}
        self._operations: Dict[str, Dict[str, Any]] = {}
        self._action_executor: Optional[Callable] = None
        # §4.5: a WSGI binding supplies an executor that runs the adopter's
        # transaction hook inside the worker thread (one transaction per request).
        self._sandbox_executor: Optional[Callable] = None
        # L4 evidence: bounded ring of observed RPC executions (never fabricated).
        self._traces: List[Dict[str, Any]] = []
        self._trace_limit = 128
        # Streaming transports (spec §2.3/§2.4): one monotonic event log feeds both
        # `Last-Event-ID` replay over SSE and server-initiated WS notifications.
        self._events: List[Dict[str, Any]] = []
        self._event_limit = 256
        self._event_seq = 0
        self._event_subscribers: List[asyncio.Queue] = []
        # §3 idempotency (wire 1.6.0): per-session key -> (params hash, first
        # final result, stored-at). Bounded by size and TTL.
        self._idempotency: Dict[str, Any] = {}
        self._idempotency_order: List[str] = []
        # Keyed edits still running. Events, not asyncio primitives: WSGI adapters
        # dispatch each request on its own thread and loop.
        self._idempotency_running: Dict[str, threading.Event] = {}
        self._idempotency_guard = threading.Lock()
        # §14.3 configured build command (None = honest `skipped`).
        self.build_command: Optional[str] = None
        # §14.2 workspace policy: permissions.query: False disables read-only query.
        self.permissions: Dict[str, Any] = dict(permissions or {})
        # §8.5 (revision v1.11): a read-only deployment does not register the writing
        # methods at all. The registry is closed at construction, so no handler can be
        # reached later — the router answers -32601 before session validation.
        # §8.4: a workspace policy `permissions.mutate: false` forces the same shape
        # (method absence), not a per-handler -32007 refusal; query policy is the one
        # registered-method refusal (§3.1 rule 5, §14.2).
        self.read_only = bool(read_only) or self.permissions.get("mutate") is False

        self._bind_rpc_methods()

    def register_operation(self, contract: Dict[str, Any]) -> None:
        """Registers a Level 3 semantic operation contract (spec §7.4/§10.4)."""
        op_id = contract.get("id")
        if not op_id:
            return
        self._operations[op_id] = contract
        self.causality.add_node(f"operation:{op_id}", "operation", op_id, metadata=contract)

    def set_action_executor(self, executor: Callable):
        """Sets the low-level HTTP / ASGI executor for simulation and mutation."""
        self._action_executor = executor

    def set_sandbox_executor(self, executor: Callable) -> None:
        """Sets the binding's sandbox executor: one adapter-owned transaction per verify.

        ASGI bindings leave this unset and let `sandbox_run` wrap the async dispatch;
        WSGI bindings must run the hook inside the worker thread, so they supply an
        executor that returns `(step_results, SandboxOutcome)` for the whole request.
        """
        self._sandbox_executor = executor

    def register_route(self, path: str, method: str, handler_name: str, summary: str = "", metadata: Optional[dict] = None):
        """Registers an HTTP route into state and causality graph."""
        route_info = {
            "path": path,
            "method": method.upper(),
            "handler": handler_name,
            "summary": summary,
            "metadata": metadata or {},
        }
        self._routes.append(route_info)

        # Update causality
        route_id = f"route:{method.upper()}:{path}"
        handler_id = f"handler:{handler_name}"
        self.causality.add_node(route_id, "route", f"{method.upper()} {path}", metadata=route_info)
        self.causality.add_node(handler_id, "handler", handler_name)
        self.causality.add_edge(route_id, handler_id, "handles")

    def register_schema(self, name: str, schema_dict: dict):
        """Registers a Pydantic or DTO schema into state and causality graph."""
        self._schemas[name] = schema_dict
        model_id = f"model:{name}"
        self.causality.add_node(model_id, "model", name, metadata={"schema": schema_dict})

    def _bind_rpc_methods(self):
        """Binds JSON-RPC methods to runtime handlers."""
        # Standard OUMV Protocol (UARP v1.1)
        bindings = [
            ("oumv/handshake", self.handle_handshake),
            ("oumv/disconnect", self.handle_disconnect),
            ("oumv/observe", self.handle_observe),
            ("oumv/understand", self.handle_understand),
            ("oumv/getSource", self.handle_get_source),
            ("oumv/mutate", self.handle_oumv_mutate),
            ("oumv/applyEdit", self.handle_oumv_mutate),
            ("oumv/previewEdit", self.handle_oumv_preview),
            ("oumv/cancel", self.handle_oumv_cancel),
            ("oumv/index", self.handle_oumv_index),
            ("oumv/query", self.handle_oumv_query),
            ("oumv/build", self.handle_oumv_build),
            ("oumv/verify", self.handle_oumv_verify),
            # Extended TokenSafe state & causality APIs
            ("state.read", self.handle_state_read),
            ("state.diff", self.handle_state_diff),
            ("causality.query", self.handle_causality_query),
            ("causality.trace", self.handle_causality_trace),
            ("mutation.simulate", self.handle_mutation_simulate),
            ("mutation.apply", self.handle_mutation_apply),
            ("verification.assert", self.handle_verification_assert),
        ]
        for method, handler in bindings:
            if self.read_only and method in READ_ONLY_ABSENT_METHODS:
                continue
            self.rpc.register(method, self._recorded(method, handler))

    def _recorded(self, method: str, handler: Callable):
        """Wraps a handler to record L4 trace evidence for every RPC execution."""

        async def wrapper(**kwargs):
            session_id = kwargs.get("sessionId")
            binding = self.credential_binding()
            # Wire 1.11.0: the rate-limit and idempotency features make the session
            # mandatory — a stateless caller cannot be budgeted or deduplicated.
            if method != "oumv/handshake" and method != "oumv/disconnect" and not session_id:
                raise OumvError(
                    VALIDATION_FAILED,
                    "VALIDATION_FAILED: sessionId is required by a runtime that meters calls — run oumv/handshake first",
                    data={"reason": "session_required"},
                )
            if method != "oumv/handshake" and method != "oumv/disconnect" and not self.sessions.validate(session_id, binding):
                raise OumvError(
                    VALIDATION_FAILED,
                    "VALIDATION_FAILED: unknown or expired sessionId — re-run oumv/handshake",
                    data={"reason": "session_expired", "sessionId": session_id},
                )
            # §3.2 (wire 1.8.0): the budget is charged after session validation (an
            # expired session is -32011, never -32012) and before the handler runs, so a
            # refused call never takes effect.
            if method != "oumv/handshake" and method != "oumv/disconnect":
                retry_after_ms = self.sessions.consume(session_id, binding)
                if retry_after_ms is not None:
                    raise OumvError(
                        RATE_LIMITED,
                        "RATE_LIMITED: per-session request limit exhausted — retry after the hint",
                        data={"reason": "rate_limited", "retryAfterMs": retry_after_ms},
                    )
            # §3 (wire 1.6.0): register before the handler runs so a concurrent
            # oumv/cancel can actually reach it. Cancellation itself is never tracked.
            request_id = str(kwargs.get("requestId") or "").strip()
            entry = None
            if request_id and method not in ("oumv/cancel", "oumv/handshake", "oumv/disconnect"):
                entry = self.cancellation.begin(str(session_id or ""), request_id)
            # A transport that keeps reading during this request waits on this
            # hook to dispatch a cancel: the request is now addressable.
            started = _REQUEST_STARTED.get()
            if started is not None:
                started()
            start = time.perf_counter()
            error = ""
            try:
                if method.startswith("oumv/"):
                    result = await handler(**kwargs)
                else:
                    # Extension methods have explicit signatures: the §2.1 envelope
                    # fields are not part of their params (wire 1.11.0).
                    envelope = {"sessionId", "requestId", "timeoutMs", "idempotencyKey"}
                    result = await handler(**{k: v for k, v in kwargs.items() if k not in envelope})
            except OumvError as exc:
                error = exc.message
                raise
            except Exception as exc:  # noqa: BLE001 - recorded, then re-raised
                error = str(exc)
                raise
            finally:
                if entry is not None:
                    self.cancellation.end(entry)
                elapsed_ms = (time.perf_counter() - start) * 1000.0
                self._record_trace(
                    method=method,
                    target=str(kwargs.get("target") or kwargs.get("path") or ""),
                    duration_ms=elapsed_ms,
                    error=error,
                )
            # A successful mutation is published after the bytes are on disk, so a
            # streaming client never sees `state` for an edit that failed to persist.
            if (
                method in ("oumv/applyEdit", "oumv/mutate")
                and isinstance(result, dict)
                and result.get("status") == "APPLIED"
            ):
                self.record_state(
                    str(result.get("path") or kwargs.get("path") or ""),
                    str(result.get("newVersion") or ""),
                    str(kwargs.get("mode") or "replace").lower(),
                )
            return result

        return wrapper

    def _record_trace(self, method: str, target: str, duration_ms: float, error: str = "") -> None:
        """Appends one observed execution to the bounded trace ring."""
        trace = {
            "method": method,
            "target": target,
            "statusCode": 500 if error else 200,
            "durationMs": round(duration_ms, 3),
            "error": error,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        if len(self._traces) >= self._trace_limit:
            self._traces.pop(0)
        self._traces.append(trace)
        self._publish_event("trace", trace)

    def _publish_event(self, kind: str, data: Dict[str, Any]) -> None:
        """Assigns the next monotonic id and fans out to live streaming clients."""
        self._event_seq += 1
        event = {
            "id": self._event_seq,
            "type": kind,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "data": data,
        }
        if len(self._events) >= self._event_limit:
            self._events.pop(0)
        self._events.append(event)
        for queue in list(self._event_subscribers):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                # A slow subscriber drops events instead of stalling a mutation.
                pass

    def record_state(self, path: str, version: str, operation: str) -> None:
        """Publishes a successful mutation (spec §2.3 `event: state`)."""
        self._publish_event("state", {"path": path, "version": version, "operation": operation})

    def events_since(self, last_id: int = 0) -> List[Dict[str, Any]]:
        """Events with an id greater than `last_id` (0 = everything in the log)."""
        return [event for event in self._events if event["id"] > last_id]

    def subscribe_events(self):
        """Returns (queue, unsubscribe) for WebSocket notifications."""
        queue: asyncio.Queue = asyncio.Queue(maxsize=32)
        self._event_subscribers.append(queue)

        def unsubscribe() -> None:
            if queue in self._event_subscribers:
                self._event_subscribers.remove(queue)

        return queue, unsubscribe

    def _traces_for(self, target: Optional[str]) -> List[Dict[str, Any]]:
        """Returns recorded traces (newest first), filtered by target when given."""
        traces = list(reversed(self._traces))
        if not target:
            return traces
        return [t for t in traces if target in (t["target"], t["method"]) or t["target"].startswith(target)]

    def _read_source(
        self,
        path: Optional[str],
        symbol: Optional[str] = None,
        start_line: Optional[int] = None,
        end_line: Optional[int] = None,
        if_version: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Reads project source with its sha256 OCC token (L3 / getSource).

        Wire 1.3.0: `startLine`/`endLine` return a 1-based inclusive window (end past
        EOF is clamped) while `version` stays the hash of the whole file, so OCC never
        depends on the window; `ifVersion` is the dedup pointer and answers
        `{unchanged: true}` with no source instead of resending bytes.
        """
        abs_path = self._resolve_project_file(path or "")
        if not abs_path or not os.path.isfile(abs_path):
            raise OumvError(RESOURCE_NOT_FOUND, f"RESOURCE_NOT_FOUND: {path}")
        with open(abs_path, "rb") as f:
            data = f.read()
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise OumvError(VALIDATION_FAILED, f"VALIDATION_FAILED: {path} is not valid UTF-8 source")
        version = "sha256:" + hashlib.sha256(data).hexdigest()
        if if_version and if_version == version:
            result = {"path": path, "version": version, "unchanged": True}
            if symbol:
                result["symbol"] = symbol
            return result

        lines = text.splitlines()
        line_count = max(1, len(lines))
        start_line = start_line if start_line and start_line > 0 else 1
        end_line = end_line if end_line and end_line > 0 else line_count
        source = text
        if symbol:
            start = next((i for i, line in enumerate(lines) if symbol in line), None)
            if start is None:
                raise OumvError(RESOURCE_NOT_FOUND, f"RESOURCE_NOT_FOUND: symbol {symbol!r} not found in {path}")
            indent = len(lines[start]) - len(lines[start].lstrip())
            end = start
            for i in range(start + 1, len(lines)):
                line = lines[i]
                if line.strip() and (len(line) - len(line.lstrip())) <= indent:
                    break
                end = i
            start_line, end_line = start + 1, end + 1

        start_line = min(max(1, start_line), line_count)
        end_line = min(max(start_line, end_line), line_count)
        source = "\n".join(lines[start_line - 1:end_line])
        result = {
            "path": path,
            "source": source,
            "version": version,
            "startLine": start_line,
            "endLine": end_line,
        }
        if symbol:
            result["symbol"] = symbol
        return result

    def credential_binding(self) -> str:
        """SHA-256 of the configured auth token; the empty token maps to "" (wire 1.11.0)."""
        token = (os.environ.get("TOKENSAFE_OUMV_AUTH_TOKEN") or "").strip()
        if not token:
            return ""
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    async def handle_handshake(self, **kwargs) -> Dict[str, Any]:
        """UARP / OUMV Protocol Handshake (session lifecycle & capability negotiation)."""
        # §11: serve our own MINOR and every earlier one; another MAJOR is -32006,
        # never a silent echo of a version this runtime cannot honour.
        requested_version = str(kwargs.get("protocolVersion") or "").strip()
        if requested_version:
            parts = requested_version.split(".")
            try:
                major, minor = int(parts[0]), int(parts[1])
            except (IndexError, ValueError):
                raise OumvError(UNSUPPORTED_CAPABILITY, f"UNSUPPORTED_CAPABILITY: protocol version {requested_version!r}")
            if major != 1 or minor > 11:
                raise OumvError(
                    UNSUPPORTED_CAPABILITY,
                    f"UNSUPPORTED_CAPABILITY: protocol version {requested_version} (this runtime serves 1.11.0)",
                )
        requested_ttl = kwargs.get("sessionTtlSeconds")
        try:
            requested_ttl = None if requested_ttl is None else int(requested_ttl)
        except (TypeError, ValueError):
            requested_ttl = None
        requested_rate_limit = kwargs.get("rateLimitRequests")
        session_id = self.sessions.create(requested_ttl, requested_rate_limit, self.credential_binding())
        granted_ttl = self.sessions.granted_ttl(requested_ttl)
        granted_rate_limit = clamp_rate_limit(requested_rate_limit)
        caps = {
            # JSON only (no YAML emitter), no frontend signals graph: the backend
            # answers causality from its own causality graph, not reactive signals.
            "observe": {"levels": ["L0", "L1", "L2", "L3", "L4"], "formats": ["json"]},
            "understand": {"causality": True, "signalsGraph": False, "impactAnalysis": True},
            "mutate": {
                "occ": True,
                "syntaxGuard": True,
                "ephemeralDispatch": False,
                "multiFile": True,
                # Wire 1.6.0: dry-run with the full guard order, no bytes written.
                "preview": True,
                # Wire 1.7.0: applyEdit accepts the same `verify` object as
                # oumv/verify and reports its verdict beside the applied edit.
                # Advertised only while applyEdit is registered (read-only
                # deployments drop the whole `mutate` block below).
                "inlineVerify": True,
            },
            # No DOM/a11y surface exists on the backend profile.
            "verify": {
                "multiMetric": True,
                "surfaceDiff": False,
                # §4.5: only claim rollback when the adopter supplied the hook that
                # actually owns the transaction (Node's `sandbox.db.run` analogue).
                "sandboxRollback": self._sandbox_executor is not None or self.db_sandbox.has_run_hook(),
                    "sandboxEphemeral": getattr(self, "_ephemeral_executor", None) is not None,
                    "assertions": True,
                    "faultAttribution": True,
                # Wire 1.6.0: oumv/build runs the configured (or requested) command.
                "build": True,
            },
            # Wire 1.6.0 optional extensions (§14).
            "index": {"symbols": True},
            "observeQuery": {"readOnly": self.db_sandbox.has_engine()},
            # Bindings this runtime mounts (spec §2.3/§2.4).
            "transports": list(self.transports),
            # Wire 1.5.0/1.6.0: lifetime negotiation, best-effort cancel, idempotent retries.
            # Wire 1.8.0: the per-session request budget is negotiated at handshake.
            "sessions": {"ttlSeconds": True, "cancel": True, "idempotency": True, "rateLimit": True},
        }
        # §8.5: a read-only runtime must not advertise what it does not register, and
        # says so explicitly so a client never mistakes absence for an old adapter.
        if self.read_only:
            caps.pop("mutate", None)
            caps.pop("verify", None)
            # Idempotent replay exists only for mutations (§3): with no write
            # method registered there is nothing a retry could replay, so the
            # claim goes away with the methods instead of advertising an
            # extension the deployment cannot serve.
            if isinstance(caps.get("sessions"), dict):
                caps["sessions"]["idempotency"] = False
            caps["readOnly"] = True
        # §3.1: honour the client's request by narrowing the advertised set. Arrays
        # are filters; an empty intersection stays empty ("cannot serve").
        requested = kwargs.get("requestedCapabilities") or {}
        req_observe = requested.get("observe") or {} if isinstance(requested, dict) else {}
        req_levels = req_observe.get("levels") or []
        req_formats = req_observe.get("formats") or []
        if req_levels:
            caps["observe"]["levels"] = [lvl for lvl in caps["observe"]["levels"] if lvl in req_levels]
        if req_formats:
            caps["observe"]["formats"] = [fmt for fmt in caps["observe"]["formats"] if fmt in req_formats]
        return {
            "protocolVersion": "1.11.0",
        # Both sides speak the older of the two when the MINOR is served.
        "negotiatedVersion": requested_version or "1.11.0",
            "profile": "backend",
            "sessionId": session_id,
            "ttlSeconds": granted_ttl,
            "rateLimit": {
                "requests": granted_rate_limit,
                "windowSeconds": DEFAULT_RATE_WINDOW_SECONDS,
            },
            "runtimeInfo": {
                "name": "tokensafe-python",
                "version": __version__,
                "framework": self.framework,
                # §3 (wire 1.10.0): the realpath this runtime serves.
                "workspaceRoot": os.path.realpath(
                    str(getattr(self.discovery, "project_root", "") or os.getcwd())),
            },
            "capabilities": caps,
        }

    async def handle_disconnect(self, sessionId: Optional[str] = None, **kwargs) -> Dict[str, Any]:  # noqa: N803 - wire name
        """Closes a handshake session (spec §3)."""
        return {"closed": self.sessions.delete(sessionId)}

    async def handle_get_source(self, path: Optional[str] = None, symbol: Optional[str] = None,
                                startLine: Optional[int] = None, endLine: Optional[int] = None,
                                ifVersion: Optional[str] = None, **kwargs) -> Dict[str, Any]:
        """Pillar 3A: source with the sha256 OCC token (same contract as Go)."""
        return self._read_source(path, symbol, start_line=startLine, end_line=endLine, if_version=ifVersion)

    _DIGEST_SKIP_DIRS = frozenset({
        ".git", "node_modules", ".venv", "venv", "__pycache__", ".tokensafe",
        ".oumv", "dist", "build", ".pytest_cache", ".mypy_cache", "target",
    })

    def workspace_digest(self) -> str:
        """§8 result versioning (wire 1.6.0): a freshness token over the workspace
        inventory (relative path, size, mtime). Any touched file changes it, so an
        agent can learn exactly when foreign edits made a cached answer stale."""
        root = self._project_root_abs() or "."
        entries: List[str] = []
        try:
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = sorted(d for d in dirnames if d not in self._DIGEST_SKIP_DIRS)
                for name in sorted(filenames):
                    abs_path = os.path.join(dirpath, name)
                    try:
                        st = os.stat(abs_path)
                    except OSError:
                        continue
                    rel = os.path.relpath(abs_path, root).replace(os.sep, "/")
                    entries.append(f"{rel}:{st.st_size}:{int(st.st_mtime_ns)}")
        except Exception:
            pass
        entries.sort()
        return self._hash_bytes("\n".join(entries).encode("utf-8"))

    async def handle_observe(self, ifVersion: Optional[str] = None, **kwargs) -> Dict[str, Any]:
        """observe with the §8 ifVersion freshness handshake (wire 1.6.0)."""
        digest = self.workspace_digest()
        token = (ifVersion or "").strip()
        if token:
            if token != digest:
                raise OumvError(
                    STALE_RESOURCE_VERSION,
                    f"STALE_RESOURCE_VERSION: the workspace changed since the caller's snapshot (expected {token}, current is {digest}) — refetch without ifVersion",
                    {"reason": "stale_version", "current": digest, "expected": token},
                )
            return {"level": (kwargs.get("level") or "L0").upper(), "format": "json", "unchanged": True, "workspaceVersion": digest}
        result = await self._observe_impl(**kwargs)
        result["workspaceVersion"] = digest
        return result

    async def handle_understand(self, ifVersion: Optional[str] = None, **kwargs) -> Dict[str, Any]:
        """understand with the §8 ifVersion freshness handshake (wire 1.6.0)."""
        digest = self.workspace_digest()
        token = (ifVersion or "").strip()
        if token:
            if token != digest:
                raise OumvError(
                    STALE_RESOURCE_VERSION,
                    f"STALE_RESOURCE_VERSION: the workspace changed since the caller's snapshot (expected {token}, current is {digest}) — refetch without ifVersion",
                    {"reason": "stale_version", "current": digest, "expected": token},
                )
            return {"query": kwargs.get("query") or "causality", "unchanged": True, "workspaceVersion": digest}
        result = await self._understand_impl(**kwargs)
        result["workspaceVersion"] = digest
        return result

    async def _observe_impl(self, level: str = "L0", target: Optional[str] = None, limit: Optional[int] = None, cursor: Optional[str] = None, **kwargs) -> Dict[str, Any]:
        """Progressive context observation (L0 Pulse, L1 Surface, L2 Contract, L3 Source, L4 Traces).

        Returns the protocol envelope `{level, format, data, tokenEstimate}` so an
        agent parses one shape across the frontend and backend profiles.
        """
        lvl = (level or "L0").upper()
        if lvl == "L0":
            # §4.1 backend L0: pulse fields only. framework/modelsCount belong to L1/L2.
            data: Dict[str, Any] = {
                "status": "HEALTHY",
                "uptimeSeconds": int(time.monotonic() - self._start_monotonic),
                "activeRoutes": len(self._routes),
                "errorCount1m": sum(1 for t in self._traces if t.get("error")),
            }
            token_estimate = 30
        elif lvl == "L1":
            page, has_more, next_cursor = self._page(self._routes, limit, cursor)
            data = {
                "endpoints": [
                    {"method": r["method"], "path": r["path"], "handlerName": r.get("handler", "")}
                    for r in page
                ],
            }
            if limit:
                data["hasMore"] = has_more
                if next_cursor:
                    data["nextCursor"] = next_cursor
            token_estimate = 30 + 15 * len(page)
        elif lvl == "L2":
            evidence = {"provenance": "runtime", "sourceAdapter": "tokensafe-python", "confidence": "confirmed"}
            if not target:
                raise OumvError(INVALID_PARAMS, "INVALID_PARAMS: target endpoint or handler required for L2 contract")
            if target:
                if target in self._operations:
                    data = {"target": target, "operation": self._operations[target], "evidence": evidence}
                elif target in self._schemas:
                    data = {"target": target, "model": target, "schema": self._schemas[target], "evidence": evidence}
                else:
                    matching = [r for r in self._routes if target in (r["path"], f"{r['method']} {r['path']}")]
                    if not matching:
                        raise OumvError(
                            RESOURCE_NOT_FOUND,
                            f"RESOURCE_NOT_FOUND: no operation, model or route matches {target!r}",
                        )
                    data = {"target": target, "routes": matching, "evidence": evidence}
            else:
                data = {
                    "models": self._schemas,
                    "routes": self._routes,
                    "operations": list(self._operations.values()),
                    "evidence": evidence,
                }
            token_estimate = 80
        elif lvl == "L3":
            if not target:
                raise OumvError(VALIDATION_FAILED, "VALIDATION_FAILED: L3 observe requires a target (path or path#symbol)")
            path, _, symbol = target.partition("#")
            data = self._read_source(path, symbol or None)
            token_estimate = 300
        elif lvl == "L4":
            traces = self._traces_for(target)
            page, has_more, next_cursor = self._page(traces, limit, cursor)
            # §4.1 backend L4 trace items are {method, path, statusCode, durationMs,
            # timestamp}: the internal record keeps `target`/`error`, the wire does not.
            def _wire_trace(t: Dict[str, Any]) -> Dict[str, Any]:
                method, path = t.get("method", ""), t.get("target", "")
                head, _, tail = path.partition(" ")
                if head.isupper() and tail:
                    method, path = head, tail
                return {
                    "method": method,
                    "path": path,
                    "statusCode": t.get("statusCode", 200),
                    "durationMs": t.get("durationMs", 0),
                    "timestamp": t.get("timestamp", ""),
                }

            data = {
                "target": target or "",
                "traces": [_wire_trace(t) for t in page],
                "traceCount": len(traces),
                "note": "" if traces else "no RPC traces recorded yet: call oumv/verify or execute a request first",
                "evidence": {"provenance": "runtime", "sourceAdapter": "tokensafe-python", "confidence": "confirmed"},
            }
            if limit:
                data["hasMore"] = has_more
                if next_cursor:
                    data["nextCursor"] = next_cursor
            token_estimate = 40 + 15 * len(page)
        else:
            raise OumvError(UNSUPPORTED_CAPABILITY, f"UNSUPPORTED_CAPABILITY: observe level {lvl}")

        return {"level": lvl, "format": "json", "data": data, "tokenEstimate": token_estimate}

    @staticmethod
    def _page(items: List[Any], limit: Optional[int], cursor: Optional[str]) -> "tuple[List[Any], bool, str]":
        """§4.1 limit/cursor: absent limit means the whole collection."""
        total = len(items)
        start = 0
        if cursor:
            try:
                start = int(cursor)
            except (TypeError, ValueError):
                start = 0
        start = max(0, min(start, total))
        if limit and limit > 0 and start + limit < total:
            end = start + limit
            return items[start:end], True, str(end)
        return items[start:], False, ""

    async def _understand_impl(self, query: str = "causality", target: Optional[str] = None, **kwargs) -> Dict[str, Any]:
        """Understands runtime causality, why_state, or structural impact analysis.

        Causality is answered from recorded RPC traces when they exist and says so
        when they do not — the static graph is reported as evidence, never as an
        observed execution.
        """
        if query in ("causality", "why_state"):
            endpoint = kwargs.get("endpoint")
            model = kwargs.get("model")
            if target and not endpoint and not model:
                if any(m in target for m in ["GET", "POST", "PUT", "DELETE", "/"]):
                    endpoint = target
                else:
                    model = target
            graph = self.causality.query(endpoint=endpoint, model=model, depth=kwargs.get("depth", 2))
            traces = self._traces_for(target)
            latest = traces[0] if traces else None
            causality = {
                "target": target or "",
                "observed": bool(traces),
                "traceCount": len(traces),
                "traceChain": [f"{t['method']} {t['target']}".strip() for t in traces[:5]],
                "statusCode": latest["statusCode"] if latest else 0,
                "latencyMs": latest["durationMs"] if latest else 0.0,
                "rootCause": (latest["error"] or "OK — no error recorded in the observed execution") if latest else "",
                "note": "" if traces else "no RPC trace recorded for this target; static graph only",
                "staticGraph": graph.model_dump(),
                "evidence": {
                    "provenance": "runtime" if traces else "static",
                    "sourceAdapter": "tokensafe-python",
                    "confidence": "confirmed" if traces else "probable",
                },
            }
            # Keep the legacy graph keys at the top level for existing clients.
            result: Dict[str, Any] = {"query": query, "target": target or "", "causality": causality}
            result.update(graph.model_dump())
            return result
        elif query == "impact":
            endpoint = kwargs.get("endpoint") or target
            model = kwargs.get("model")
            res = self.causality.query(endpoint=endpoint, model=model, depth=kwargs.get("depth", 3))
            static = res.model_dump()
            impact = {
                "target": target or endpoint or model or "",
                "affectedSymbols": [n.get("id") for n in static.get("nodes", []) if isinstance(n, dict)],
                "breakingRisk": "UNKNOWN",
                "summary": f"{len(static.get('nodes', []))} nodes, {len(static.get('edges', []))} edges in the static causality graph",
                "observed": False,
                "evidence": {"provenance": "static", "sourceAdapter": "tokensafe-python", "confidence": "probable"},
            }
            return {"query": "impact", "target": impact["target"], "impact": impact, "impactAnalysis": static}
        # §5.2: an unknown query is -32006, never a success with an "ok" body.
        raise OumvError(
            UNSUPPORTED_CAPABILITY,
            f"UNSUPPORTED_CAPABILITY: unknown understand query {query!r}",
            {"reason": "unknown_query"},
        )

    _MODE_REQUIRED_FIELDS = (
        ("symbol", "mode_required_with_symbol", "symbol"),
        ("hunks", "mode_required_with_hunks", "patch"),
        ("renameTo", "mode_required_with_rename_to", "rename"),
    )

    @classmethod
    def _require_mode_for_scoped_fields(cls, item: Dict[str, Any]) -> None:
        """§4.3: `mode` is mandatory when `symbol`, `hunks` or `renameTo` is present.

        An absent mode defaults to `replace`, and a replace ignores those fields:
        a symbol edit used to write the snippet as the WHOLE file, truncating
        every other declaration.
        """
        raw = item.get("mode")
        mode = str(raw or "").strip().lower()
        if mode and mode != "replace":
            return
        for field, reason, expected_mode in cls._MODE_REQUIRED_FIELDS:
            value = item.get(field)
            present = bool(value) if not isinstance(value, list) else bool(value)
            if present:
                raise OumvError(
                    INVALID_PARAMS,
                    f"INVALID_PARAMS: mode is required when {field} is present; "
                    f"send mode='{expected_mode}' (replace would ignore the field and overwrite the whole file)",
                    {"reason": reason},
                )

    async def handle_oumv_mutate(self, **kwargs) -> Dict[str, Any]:
        """Applies an OCC source edit — with §3 idempotency replay when a key is given."""
        key = self._idempotency_key(kwargs)
        if not key:
            return await self._apply_edit_dispatch(**kwargs)
        params_hash = self._canonical_params("oumv/applyEdit", kwargs)
        done = threading.Event()
        while True:
            with self._idempotency_guard:
                cached = self._idempotency_lookup(key, params_hash)
                if cached is not None:
                    return cached
                running = self._idempotency_running.get(key)
                if running is None:
                    self._idempotency_running[key] = done
                    break
            # Only a success is replayed; after a failure this request runs itself.
            await asyncio.to_thread(running.wait)
        try:
            result = await self._apply_edit_dispatch(**kwargs)
            if isinstance(result, dict) and result.get("status") == "APPLIED":
                with self._idempotency_guard:
                    self._idempotency_store(key, params_hash, result)
            return result
        finally:
            with self._idempotency_guard:
                self._idempotency_running.pop(key, None)
            done.set()

    def _idempotency_key(self, kwargs: Dict[str, Any]) -> Optional[str]:
        """Session-scoped idempotency key (§3); None when the client sent none."""
        key = kwargs.get("idempotencyKey")
        if not key:
            return None
        return f"{kwargs.get('sessionId') or 'default'}:{key}"

    _IDEMPOTENCY_LIMIT = 1024
    _IDEMPOTENCY_TTL_SECONDS = 3600
    _ENVELOPE_FIELDS = frozenset({"sessionId", "requestId", "timeoutMs", "idempotencyKey"})

    @classmethod
    def _canonical_params(cls, method: str, params: Dict[str, Any]) -> str:
        """SHA-256 of method plus params (§3), minus retry-variable envelope fields."""
        canonical = {key: value for key, value in params.items() if key not in cls._ENVELOPE_FIELDS}
        payload = json.dumps([method, canonical], sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _idempotency_lookup(self, key: str, params_hash: str) -> Optional[Dict[str, Any]]:
        entry = self._idempotency.get(key)
        if entry is None:
            return None
        stored_hash, result, stored_at = entry
        if time.time() - stored_at > self._IDEMPOTENCY_TTL_SECONDS:
            self._idempotency.pop(key, None)
            return None
        if stored_hash != params_hash:
            raise OumvError(
                CONFLICT_DETECTED,
                "CONFLICT_DETECTED: idempotencyKey was already used for a different request",
                {"reason": "idempotency_key_reused"},
            )
        return result

    def _idempotency_store(self, key: str, params_hash: str, result: Dict[str, Any]) -> None:
        if key not in self._idempotency:
            self._idempotency_order.append(key)
        self._idempotency[key] = (params_hash, result, time.time())
        while len(self._idempotency) > self._IDEMPOTENCY_LIMIT and self._idempotency_order:
            oldest = self._idempotency_order.pop(0)
            self._idempotency.pop(oldest, None)

    async def _apply_edit_dispatch(self, **kwargs) -> Dict[str, Any]:
        """Dispatches applyEdit (replace/create/symbol/delete/rename/patch/batch)."""
        if "action" in kwargs or ("path" in kwargs and ("method" in kwargs or "body" in kwargs)):
            sim = await self.handle_mutation_simulate(**kwargs)
            return sim.model_dump()

        path = kwargs.get("path") or kwargs.get("filePath")
        symbol = kwargs.get("symbol")
        replacement = kwargs.get("replacement")
        if replacement is None:
            replacement = kwargs.get("source")
        expected_version = kwargs.get("expectedVersion") or kwargs.get("expected_version")
        rename_to = kwargs.get("renameTo") or kwargs.get("rename_to")
        hunks = kwargs.get("hunks")
        edits = kwargs.get("edits")
        # Wire 1.5.0: a request carrying `edits` is a multi-file atomic batch.
        if isinstance(edits, list) and edits:
            # Wire 1.7.0: verify needs one unambiguous edited file. A batch that also
            # asks for a verdict is refused before anything is staged or written —
            # never silently skipped, so a client never believes a probe ran.
            if kwargs.get("verify") is not None:
                raise OumvError(
                    VALIDATION_FAILED,
                    "VALIDATION_FAILED: verify is not supported on an applyEdit batch; "
                    "send a single edit or call verify separately",
                    {"reason": "verify_not_batchable"},
                )
            return self._apply_edit_batch(edits)
        mode = str(kwargs.get("mode") or "replace").lower()
        self._require_mode_for_scoped_fields(kwargs)
        if mode not in ("replace", "create", "symbol", "delete", "rename", "patch"):
            raise OumvError(
                UNSUPPORTED_CAPABILITY,
                f"UNSUPPORTED_CAPABILITY: unknown applyEdit mode {mode!r}",
                {"reason": "unknown_mode"},
            )

        if mode == "create":
            result = self._create_source_file(path=path, replacement=replacement, expected_version=expected_version)
        elif mode == "delete":
            result = self._delete_source_file(path=path, replacement=replacement, expected_version=expected_version)
        elif mode == "rename":
            result = self._rename_source_file(
                path=path, rename_to=rename_to, replacement=replacement, expected_version=expected_version
            )
        elif mode == "patch":
            result = self._apply_patch_edit(
                path=path, hunks=hunks, expected_version=expected_version
            )
        elif replacement is None:
            # No replacement: report the current OCC version (getSource-style probe).
            version = self._file_version(path)
            if version is None:
                raise OumvError(RESOURCE_NOT_FOUND, f"RESOURCE_NOT_FOUND: file not found inside project root: {path}")
            return {"status": "CURRENT", "path": path, "symbol": symbol, "version": version}
        elif mode == "symbol":
            result = self._apply_symbol_edit(
                path=path, symbol=symbol, replacement=str(replacement), expected_version=expected_version
            )
        else:
            result = self._apply_source_edit(
                path=path, symbol=symbol, replacement=replacement, expected_version=expected_version
            )

        # Wire 1.7.0 (§4.3): after a successful single-file edit, run the caller's
        # verification request in-process. Guard order is unchanged — the bytes are
        # already on disk, so neither a failed verdict nor a dispatch error ever
        # rolls the edit back; exactly one of `verify`/`verifyError` is attached.
        verify_request = kwargs.get("verify")
        if isinstance(verify_request, dict) and result.get("status") == "APPLIED":
            result = await self._apply_inline_verify(result, verify_request)
        return result

    async def _apply_inline_verify(
        self, result: Dict[str, Any], verify_request: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Runs an applyEdit `verify` object and attaches its outcome beside the edit.

        `verify` carries the normal verify result; `verifyError` is the JSON-RPC
        error object `{code, message, data?}` when the dispatch itself failed
        (unsupported sandbox mode, no probe target, no mounted executor, ...).
        """
        try:
            verdict = await self.handle_oumv_verify(**verify_request)
        except OumvError as exc:
            error: Dict[str, Any] = {"code": exc.code, "message": exc.message}
            if exc.data is not None:
                error["data"] = exc.data
            result["verifyError"] = error
        except Exception as exc:  # noqa: BLE001 - reported as a dispatch error, never fatal
            result["verifyError"] = {"code": INTERNAL_ERROR, "message": f"INTERNAL_ERROR: {exc}"}
        else:
            if hasattr(verdict, "model_dump"):
                verdict = verdict.model_dump()
            result["verify"] = verdict
        return result

    # ------------------------------------------------------------------
    # Wire 1.6.0: previewEdit (§4.4), cancel (§3), index/query/build (§14)
    # ------------------------------------------------------------------

    async def handle_oumv_preview(self, **kwargs) -> Dict[str, Any]:
        """§4.4 dry-run: applyEdit's guard order, no bytes written."""
        key = self._idempotency_key(kwargs)
        params_hash = self._canonical_params("oumv/previewEdit", kwargs)
        if key:
            with self._idempotency_guard:
                cached = self._idempotency_lookup(key, params_hash)
            if cached is not None:
                return cached
        edits = kwargs.get("edits")
        items: List[Dict[str, Any]] = list(edits) if isinstance(edits, list) and edits else [kwargs]
        if not items or len(items) > 16:
            raise OumvError(
                VALIDATION_FAILED,
                "VALIDATION_FAILED: batch must hold 1..16 items",
                {"reason": "batch_size"},
            )
        previews: List[Dict[str, Any]] = []
        for item in items:
            previews.append(self._preview_one(item))
        result = {"status": "PREVIEW", "applied": False, "previews": previews}
        if key:
            with self._idempotency_guard:
                self._idempotency_store(key, params_hash, result)
        return result

    def _preview_one(self, item: Dict[str, Any]) -> Dict[str, Any]:
        path = item.get("path") or item.get("filePath")
        mode = str(item.get("mode") or "replace").lower()
        self._require_mode_for_scoped_fields(item)
        if mode not in ("replace", "create", "symbol", "delete", "rename", "patch"):
            raise OumvError(
                UNSUPPORTED_CAPABILITY,
                f"UNSUPPORTED_CAPABILITY: unknown preview mode {mode!r}",
                {"reason": "unknown_mode", "path": path},
            )
        expected_version = item.get("expectedVersion")
        replacement = item.get("replacement")
        if replacement is None:
            replacement = item.get("source")
        if mode in ("delete", "rename"):
            abs_source, abs_target = self._removal_paths(
                mode=mode, path=path, rename_to=item.get("renameTo"), replacement=replacement
            )
            self._check_removal(
                mode=mode, path=path, abs_source=abs_source, rename_to=item.get("renameTo"),
                abs_target=abs_target, expected_version=expected_version,
            )
            return {
                "path": path,
                "mode": mode,
                "unchanged": False,
                "currentVersion": expected_version,
                "syntaxCheck": {"status": "skipped"},
                "wouldApply": True,
            }
        abs_path = self._resolve_project_file(path or "")
        exists = bool(abs_path) and os.path.isfile(abs_path)
        if mode == "create":
            if expected_version:
                raise OumvError(
                    VALIDATION_FAILED,
                    "VALIDATION_FAILED: expectedVersion must be omitted for mode=create",
                    {"reason": "create_forbids_version", "path": path},
                )
            if exists:
                raise OumvError(
                    CONFLICT_DETECTED,
                    f"CONFLICT_DETECTED: file already exists: {path}",
                    {"reason": "file_exists", "path": path},
                )
            current_bytes = b""
        else:
            current_bytes = self._read_existing(path, abs_path, exists)
            if not expected_version:
                raise OumvError(
                    VALIDATION_FAILED,
                    "VALIDATION_FAILED: expectedVersion is required to preview an edit of an existing file",
                    {"reason": "expected_version_required", "path": path, "current": self._hash_bytes(current_bytes)},
                )
            current_version = self._hash_bytes(current_bytes)
            if expected_version != current_version:
                raise OumvError(
                    CONFLICT_DETECTED,
                    f"CONFLICT_DETECTED: version mismatch: expected {expected_version}, current is {current_version}",
                    {"reason": "version_mismatch", "path": path},
                )
        if mode == "patch":
            new_text, _relocated = self._render_patch(current_bytes, item.get("hunks"))
        elif replacement is None:
            raise OumvError(
                VALIDATION_FAILED,
                f"VALIDATION_FAILED: replacement is required for mode={mode}",
                {"reason": "replacement_required", "path": path},
            )
        elif mode == "symbol":
            new_text = self._render_symbol(path, current_bytes, item.get("symbol"), str(replacement))
        else:
            new_text = str(replacement)
        syntax = self._checked_syntax(abs_path or os.path.join(self._project_root_abs(), "preview.tmp"), new_text)
        current_text = current_bytes.decode("utf-8", errors="replace")
        new_version = self._hash_bytes(new_text.encode("utf-8"))
        diff = ""
        if current_text != new_text:
            diff = "".join(
                difflib.unified_diff(
                    current_text.splitlines(keepends=True),
                    new_text.splitlines(keepends=True),
                    fromfile=f"a/{path}",
                    tofile=f"b/{path}",
                )
            )[:16000]
        return {
            "path": path,
            "mode": mode,
            "unchanged": current_text == new_text,
            "currentVersion": self._hash_bytes(current_bytes) if exists else None,
            "newVersion": new_version,
            "diff": diff,
            "syntaxCheck": syntax,
            "wouldApply": True,
        }

    def _read_existing(self, path: str, abs_path: Optional[str], exists: bool) -> bytes:
        if not exists:
            raise OumvError(
                RESOURCE_NOT_FOUND,
                f"RESOURCE_NOT_FOUND: file not found inside project root: {path}",
                {"reason": "resource_not_found", "path": path},
            )
        with open(abs_path, "rb") as f:  # type: ignore[arg-type]
            return f.read()

    @staticmethod
    def _hash_bytes(data: bytes) -> str:
        return "sha256:" + hashlib.sha256(data).hexdigest()

    async def handle_oumv_cancel(self, requestId: Optional[str] = None, target: Optional[str] = None,
                                 **kwargs) -> Dict[str, Any]:
        """§3 (wire 1.6.0) best-effort cancellation: cooperative, never an error.

        A request the runtime is executing is flagged (and a build subprocess is
        stopped); it then answers -32008 reason="cancelled". A finished requestId
        reports finished, an unknown one reports not-cancelled.
        """
        session_id = str(kwargs.get("sessionId") or "")
        effective = str(requestId or "").strip()
        target_last = str(target or "").strip() == "last"
        if not effective and not target_last:
            raise OumvError(
                VALIDATION_FAILED,
                'VALIDATION_FAILED: requestId is required (or target="last")',
                data={"reason": "request_id_required"},
            )
        return self.cancellation.cancel(session_id, effective, target_last)

    async def handle_oumv_index(self, query: str = "", kinds: Optional[List[str]] = None,
                                scope: Optional[str] = None, limit: int = 25, **kwargs) -> Dict[str, Any]:
        """§14.1 repo-wide symbol search over the Python AST."""
        q = str(query or "").strip()
        if not q:
            raise OumvError(INVALID_PARAMS, "INVALID_PARAMS: query is required")
        root_abs = self._project_root_abs() or "."
        q_lower = q.lower()
        kind_filter = {str(k).lower() for k in (kinds or [])}
        scored: List[Tuple[int, Dict[str, Any]]] = []
        total_files = 0
        for dirpath, dirnames, filenames in os.walk(root_abs):
            dirnames[:] = [d for d in dirnames if d not in {
                ".git", "node_modules", ".venv", "venv", "__pycache__", ".tokensafe",
                ".oumv", "dist", "build", ".pytest_cache", ".mypy_cache",
            }]
            for name in filenames:
                if not name.endswith(".py"):
                    continue
                abs_path = os.path.join(dirpath, name)
                rel = os.path.relpath(abs_path, root_abs).replace(os.sep, "/")
                if scope and not rel.startswith(str(scope).lstrip("/")):
                    continue
                try:
                    if os.path.getsize(abs_path) > 512 * 1024:
                        continue
                    with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
                        tree = ast.parse(f.read())
                except Exception:
                    continue
                total_files += 1
                for node in ast.walk(tree):
                    kind = {
                        ast.FunctionDef: "function",
                        ast.AsyncFunctionDef: "function",
                        ast.ClassDef: "class",
                    }.get(type(node))
                    if kind is None:
                        continue
                    name = node.name
                    n_lower = name.lower()
                    if q_lower == n_lower:
                        rank = 0
                    elif n_lower.startswith(q_lower):
                        rank = 1
                    elif q_lower in n_lower:
                        rank = 2
                    else:
                        continue
                    if kind_filter and kind not in kind_filter:
                        continue
                    signature = f"{name}(...)" if kind == "function" else name
                    scored.append((rank, {
                        "resourceId": f"{kind}:{name}@{rel}",
                        "name": name,
                        "kind": kind,
                        "file": rel,
                        "lines": [getattr(node, "lineno", 0), getattr(node, "end_lineno", getattr(node, "lineno", 0))],
                        "signature": signature,
                        "match": {0: "exact", 1: "prefix", 2: "substring"}[rank],
                    }))
        scored.sort(key=lambda pair: (pair[0], pair[1]["file"], pair[1]["name"]))
        cap = max(1, min(int(limit or 25), 200))
        matches = [entry for _rank, entry in scored[:cap]]
        return {
            "matches": matches,
            "truncated": len(scored) > len(matches),
            "totalMatches": len(scored),
        }

    async def handle_oumv_query(self, sql: str = "", params: Optional[List[Any]] = None,
                                limit: int = 100, **kwargs) -> Dict[str, Any]:
        """§14.2 runtime-enforced read-only data access (capability observeQuery.readOnly)."""
        # Policy first: a workspace that disables query answers -32007 even with an engine wired.
        if self.permissions.get("query") is False:
            raise OumvError(
                PERMISSION_DENIED,
                "PERMISSION_DENIED: the workspace policy disables read-only query (permissions.query: false)",
                {"reason": "query_disabled"},
            )
        engine = self.db_sandbox._engine
        if not self.db_sandbox.has_engine():
            raise OumvError(
                UNSUPPORTED_CAPABILITY,
                "UNSUPPORTED_CAPABILITY: no database engine is wired into this runtime",
                {"reason": "capability_not_advertised"},
            )
        raw_sql = str(sql or "").strip()
        if not self._is_read_only_sql(raw_sql):
            raise OumvError(
                SECURITY_VIOLATION,
                "SECURITY_VIOLATION: only single read-only SELECT/EXPLAIN/PRAGMA/WITH statements are accepted",
                {"reason": "query_forbidden"},
            )
        statement = raw_sql.rstrip(";").strip()
        target = getattr(engine, "sync_engine", engine)
        cap = max(1, min(int(limit or 100), 1000))
        with target.connect() as conn:
            # §14.2: the read runs inside a transaction that is always rolled back, so a
            # statement with side effects (a data-modifying CTE, a writing function)
            # cannot persist even when it slips past the prefix allow-list.
            dialect = getattr(getattr(target, "dialect", None), "name", "")
            transaction = conn.begin()
            sqlite_ro_set = False
            try:
                if dialect in ("mysql", "mariadb"):
                    # begin() sends nothing to the server, and MySQL refuses SET
                    # TRANSACTION once one is open: start it read-only explicitly.
                    conn.exec_driver_sql("START TRANSACTION READ ONLY")
                elif dialect == "postgresql":
                    conn.exec_driver_sql("SET TRANSACTION READ ONLY")
                elif dialect == "sqlite":
                    conn.exec_driver_sql("PRAGMA query_only = 1")
                    sqlite_ro_set = True
                # Driver SQL: `params` is positional in the driver's own placeholder
                # style, and text() would read `:word` inside a literal as a bind.
                # no_parameters keeps a literal `%` intact when nothing is bound.
                result = conn.exec_driver_sql(
                    statement,
                    tuple(params) if params else None,
                    execution_options={"no_parameters": True},
                )
                columns = [str(c) for c in (result.keys() or [])]
                fetched = [list(r) for r in result.fetchmany(cap + 1)]
            finally:
                try:
                    transaction.rollback()
                finally:
                    if sqlite_ro_set:
                        try:
                            # SQLite PRAGMA query_only is connection-scoped; reset
                            # before returning the connection to the host app pool.
                            conn.exec_driver_sql("PRAGMA query_only = 0")
                        except Exception:
                            conn.invalidate()
        truncated = len(fetched) > cap
        rows = fetched[:cap]
        return {
            "columns": columns,
            "rows": rows,
            "rowCount": len(rows),
            "truncated": truncated,
        }

    @staticmethod
    def _strip_sql_comments_and_strings(sql: str) -> Optional[str]:
        """Removes comments and literals; None when the text is malformed or ambiguous.

        Text that PostgreSQL, MySQL, SQLite and SQL Server would tokenize differently
        is refused, never guessed.
        """
        out: List[str] = []
        # Inside [...] SQLite and SQL Server read an identifier where PostgreSQL reads
        # a subscript. Both agree again at `]`, unless a literal or comment hides it.
        in_bracket = False
        n = len(sql)
        i = 0
        while i < n:
            ch = sql[i]
            nxt = sql[i + 1] if i + 1 < n else ""
            if ch == "-" and nxt == "-":
                # MySQL needs whitespace after `--`; otherwise it is arithmetic.
                if i + 2 < n and sql[i + 2] not in " \t\r\n\v\f":
                    return None
                nl = sql.find("\n", i)
                comment = sql[i : n if nl == -1 else nl].removesuffix("\r")
                # PostgreSQL also ends the comment at a bare CR.
                if "\r" in comment or (in_bracket and "]" in comment):
                    return None
                if nl == -1:
                    return "".join(out)
                out.append(" ")
                i = nl + 1
                continue
            if ch == "#":
                return None
            if ch == "$":
                if nxt == "$":
                    return None
                if nxt and (nxt.isalpha() or nxt == "_" or nxt >= "\x80"):
                    j = i + 2
                    while j < n and (sql[j].isalnum() or sql[j] == "_" or sql[j] >= "\x80"):
                        j += 1
                    if j < n and sql[j] == "$":
                        return None
            if ch == "/" and nxt == "*":
                # MySQL / MariaDB executable comment.
                if sql.startswith(("!", "M!"), i + 2):
                    return None
                j = i + 2
                closed = False
                while j + 1 < n:
                    if sql[j] == "/" and sql[j + 1] == "*":
                        return None
                    if sql[j] == "*" and sql[j + 1] == "/":
                        j += 2
                        closed = True
                        break
                    j += 1
                if not closed or (in_bracket and "]" in sql[i:j]):
                    return None
                out.append(" ")
                i = j
                continue
            if ch in ("'", '"', "`"):
                quote = ch
                start = i
                i += 1
                closed = False
                while i < n:
                    if quote != "`" and sql[i] == "\\" and i + 1 < n and sql[i + 1] == quote:
                        return None
                    if sql[i] == quote:
                        if i + 1 < n and sql[i + 1] == quote:
                            i += 2
                            continue
                        closed = True
                        i += 1
                        break
                    i += 1
                if not closed or (in_bracket and "]" in sql[start:i]):
                    return None
                out.append(" _LIT_ " if quote == "'" else " _QID_ ")
                continue
            if ch == "[":
                in_bracket = True
            elif ch == "]":
                # SQL Server escapes a bracket as ]]; elsewhere it closes two levels.
                if nxt == "]":
                    return None
                in_bracket = False
            out.append(ch)
            i += 1
        return "".join(out)

    @classmethod
    def _is_read_only_sql(cls, sql: str) -> bool:
        stripped = cls._strip_sql_comments_and_strings(sql)
        if stripped is None:
            return False
        single = stripped.strip()
        if single.endswith(";"):
            single = single[:-1].strip()
        if not single or ";" in single:
            return False
        first_match = re.match(r"^([A-Za-z]+)\b", single)
        if not first_match:
            return False
        first = first_match.group(1).upper()
        if first not in ("SELECT", "EXPLAIN", "PRAGMA", "WITH"):
            return False
        mutating_pragma = (
            r"^PRAGMA\s+(?:[A-Z0-9_]+\.)?(WRITABLE_SCHEMA|JOURNAL_MODE|SYNCHRONOUS|"
            r"FOREIGN_KEYS|TEMP_STORE|LOCKING_MODE|AUTO_VACUUM|USER_VERSION|APPLICATION_ID|"
            r"QUERY_ONLY|WAL_CHECKPOINT|BUSY_TIMEOUT|CACHE_SIZE|MMAP_SIZE|OPTIMIZE|"
            r"INCREMENTAL_VACUUM|SHRINK_MEMORY|RECURSIVE_TRIGGERS|IGNORE_CHECK_CONSTRAINTS|"
            r"TRUSTED_SCHEMA)\b"
        )
        if first == "PRAGMA" and ("=" in single or "(" in single or re.search(mutating_pragma, single, re.I)):
            return False
        forbidden = (
            r"\b(INSERT|UPDATE|DELETE|MERGE|REPLACE|UPSERT|DROP|ALTER|CREATE|TRUNCATE|"
            r"ATTACH|DETACH|VACUUM|REINDEX|COPY|CALL|DO|GRANT|REVOKE|LOCK|SET|"
            r"COMMIT|ROLLBACK|BEGIN|RELEASE|SAVEPOINT|EXEC|EXECUTE|LOAD|IMPORT|"
            r"LOAD_FILE|LO_EXPORT|LO_IMPORT|PG_READ_FILE|PG_READ_BINARY_FILE|PG_LS_DIR|"
            r"PG_STAT_FILE|PG_WRITE_FILE|DBLINK|DBLINK_EXEC|PG_TERMINATE_BACKEND|"
            r"PG_CANCEL_BACKEND|SET_CONFIG|WRITABLE_SCHEMA)\b|\bINTO\s+(OUTFILE|DUMPFILE)\b"
        )
        # A call through a quoted name ("pg_read_file"(...)) is invisible to the list above.
        return re.search(forbidden, single, re.I) is None and re.search(r"_QID_\s*\(", single) is None

    async def handle_oumv_build(self, command: Optional[str] = None, target: Optional[str] = None,
                                timeoutMs: Optional[int] = None, **kwargs) -> Dict[str, Any]:
        """§14.3 run the build/test command and return structured diagnostics."""
        requested = str(command or "").strip()
        root_abs = self._project_root_abs() or "."
        configured = str(self.build_command or "").strip()
        if requested:
            cmd, source = requested, "client"
        elif configured:
            cmd, source = configured, "option"
        else:
            # No client command, no host option: use what the project declared
            # (policy commands.build, then a Makefile build target). Nothing is
            # invented; Python has no standard build-script declaration.
            declared = project_build_command(root_abs)
            if not declared:
                return {
                    "status": "skipped",
                    "command": "none",
                    "diagnostics": [],
                    "skipReason": (
                        "no build command is declared in this project; set commands.build "
                        "in .tokensafe/oumv.json or pass command"
                    ),
                    "commandSource": "none",
                }
            cmd, source = declared, "project"
        # §14.3: a client-supplied command is executable code. The host's own
        # default runs as configured; a client-named command must be allowlisted.
        if requested and not build_command_allowed(requested, root_abs):
            raise OumvError(
                SECURITY_VIOLATION,
                "SECURITY_VIOLATION: build command is not in the configured allowlist "
                "(set TOKENSAFE_OUMV_BUILD_ALLOWLIST or .tokensafe/oumv.json build.allowlist)",
                {"reason": "build_command_not_allowed", "command": requested},
            )
        try:
            argv = shlex.split(cmd)
        except ValueError as exc:
            return {
                "status": "failed",
                "command": cmd,
                "diagnostics": [{"severity": "error", "source": "build", "message": f"unparseable command: {exc}", "reason": "invalid_command"}],
            }
        timeout_s = max(1.0, min(float(timeoutMs or 120000), 600000) / 1000.0)
        started = time.perf_counter()
        entry = self.cancellation.find(kwargs.get("sessionId"), kwargs.get("requestId"))
        # §3 cooperative cancellation: an async child lets oumv/cancel terminate the
        # process from another coroutine; the build then answers -32008 instead of
        # reporting a verdict it never reached. A sync subprocess would block the
        # event loop and no cancel could ever interleave.
        _BUILD_STREAM_CAP = 4 * 1024 * 1024

        async def _read_bounded(stream) -> bytes:
            if stream is None:
                return b""
            chunks: List[bytes] = []
            total = 0
            while True:
                chunk = await stream.read(65536)
                if not chunk:
                    break
                if total < _BUILD_STREAM_CAP:
                    keep = chunk[: _BUILD_STREAM_CAP - total]
                    chunks.append(keep)
                    total += len(keep)
            return b"".join(chunks)

        def _kill_proc_group(p) -> None:
            try:
                if os.name != "nt":
                    os.killpg(os.getpgid(p.pid), signal.SIGKILL)
                else:
                    p.kill()
            except (OSError, ProcessLookupError):
                try:
                    p.kill()
                except (OSError, ProcessLookupError):
                    pass

        proc = await asyncio.create_subprocess_exec(  # noqa: S603 - operator-configured command
            *argv, cwd=root_abs,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=(os.name != "nt"),
        )
        if entry is not None:
            entry.attach_process(proc)
        try:
            try:
                stdout_bytes, stderr_bytes, _ = await asyncio.wait_for(
                    asyncio.gather(_read_bounded(proc.stdout), _read_bounded(proc.stderr), proc.wait()),
                    timeout=timeout_s,
                )
            except asyncio.TimeoutError:
                _kill_proc_group(proc)
                await proc.wait()
                # §3: an expired budget is a protocol error, not a verdict.
                raise OumvError(
                    -32008,
                    f"RUNTIME_UNAVAILABLE: build timed out after {int(timeout_s * 1000)} ms",
                    {"reason": "timeout"},
                )
            except asyncio.CancelledError:
                _kill_proc_group(proc)
                await proc.wait()
                raise
        finally:
            if entry is not None and entry.process is proc:
                entry.process = None
        if entry is not None and entry.cancelled:
            raise OumvError(
                RUNTIME_UNAVAILABLE,
                "RUNTIME_UNAVAILABLE: request cancelled",
                data={"reason": "cancelled"},
            )
        stdout = (stdout_bytes or b"").decode("utf-8", errors="replace")
        stderr = (stderr_bytes or b"").decode("utf-8", errors="replace")
        returncode = proc.returncode or 0
        duration_ms = int((time.perf_counter() - started) * 1000)
        diagnostics: List[Dict[str, Any]] = []
        for line in (stderr + "\n" + stdout).splitlines():
            if not line.strip():
                continue
            low = line.lower()
            severity = "error" if "error" in low or "failed" in low else ("warning" if "warn" in low else "info")
            diagnostics.append({"severity": severity, "source": "build", "message": line[:500], "tool": argv[0]})
            if len(diagnostics) >= 50:
                break
        # Wire 1.6.0: failures the build already observed flow on the push transports.
        for diag in [d for d in diagnostics if d["severity"] == "error"][:20]:
            self._publish_event("diagnostic", diag)
        return {
            "status": "passed" if returncode == 0 else "failed",
            "command": cmd,
            "commandSource": source,
            "diagnostics": diagnostics,
            "durationMs": duration_ms,
            "truncated": len(diagnostics) >= 50,
        }

    def _apply_patch_edit(self, *, path: str, hunks: Any, expected_version: Optional[str]) -> Dict[str, Any]:
        """mode=patch (spec §4.3, wire 1.3.0): splice exact snippets under OCC.

        Hunks apply in order to the evolving text; the first failure aborts with no
        bytes written. Legacy `version`/`mode` keys are never emitted.
        """
        root_abs = self._project_root_abs()
        abs_path = self._resolve_project_file(path or "")
        if not abs_path or not os.path.isfile(abs_path):
            raise OumvError(RESOURCE_NOT_FOUND, f"RESOURCE_NOT_FOUND: {path}")
        with open(abs_path, "rb") as f:
            current_bytes = f.read()
        current_version = "sha256:" + hashlib.sha256(current_bytes).hexdigest()
        if not expected_version:
            raise OumvError(
                VALIDATION_FAILED,
                "VALIDATION_FAILED: expectedVersion is required to edit an existing file — call oumv/getSource (or observe L3) and pass its version",
                {"reason": "expected_version_required", "current": current_version},
            )
        if expected_version != current_version:
            diff_info = self._occ_conflict_diff("", current_bytes.decode("utf-8", errors="replace"))
            raise OumvError(
                CONFLICT_DETECTED,
                f"CONFLICT_DETECTED: version mismatch: expected {expected_version}, current is {current_version}",
                {"reason": "version_mismatch", "expected": expected_version, "current": current_version, **diff_info},
            )

        text, relocated = self._render_patch(current_bytes, hunks)
        syntax_check = self._checked_syntax(abs_path, text)

        backup_path = None
        try:
            backup_dir = os.path.join(root_abs, ".tokensafe", "backups")
            os.makedirs(backup_dir, exist_ok=True)
            digest = hashlib.sha256(current_bytes).hexdigest()[:8]
            backup_path = os.path.join(backup_dir, f"{digest}_{os.path.basename(abs_path)}.bak")
            with open(backup_path, "wb") as f:
                f.write(current_bytes)
        except Exception:
            backup_path = None

        with self._file_lock(abs_path):
            with open(abs_path, "rb") as handle:
                fresh_bytes = handle.read()
            fresh = "sha256:" + hashlib.sha256(fresh_bytes).hexdigest()
            if fresh != expected_version:
                diff_info = self._occ_conflict_diff(text, fresh_bytes.decode("utf-8", errors="replace"))
                raise OumvError(
                    CONFLICT_DETECTED,
                    f"CONFLICT_DETECTED: version mismatch: expected {expected_version}, current is {fresh}",
                    {"reason": "version_mismatch", "expected": expected_version, "current": fresh, **diff_info},
                )
            self._atomic_write(abs_path, text)

        result = {
            "status": "APPLIED",
            "path": path,
            "newVersion": "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "syntaxCheck": syntax_check,
            "hunksApplied": len(hunks),
        }
        if relocated:
            result["relocated"] = relocated
        if backup_path:
            result["backupPath"] = backup_path
            result["rollbackHint"] = f"Previous content backed up at {backup_path}"
        return result

    def _render_patch(self, current: bytes, hunks: Any) -> "tuple[str, List[Dict[str, Any]]]":
        """Text mode=patch would write; shared by applyEdit and previewEdit."""
        if not isinstance(hunks, list) or not hunks:
            raise OumvError(
                VALIDATION_FAILED,
                "VALIDATION_FAILED: hunks is required for mode=patch",
                {"reason": "hunks_required"},
            )
        return self._splice_hunks(current.decode("utf-8"), hunks)

    def _splice_hunks(self, text: str, hunks: List[Dict[str, Any]]) -> "tuple[str, List[Dict[str, Any]]]":
        """Applies patch hunks in order to the evolving text (shared by patch and batch)."""
        relocated: List[Dict[str, Any]] = []
        for index, hunk in enumerate(hunks):
            hunk = hunk or {}
            target = hunk.get("target") or ""
            replacement = hunk.get("replacement")
            replacement = "" if replacement is None else str(replacement)
            if not target:
                raise OumvError(
                    VALIDATION_FAILED,
                    f"VALIDATION_FAILED: hunk {index} has an empty target",
                    {"reason": "target_required", "hunk": index},
                )
            start_off, end_off = self._hunk_window(text, hunk, index)
            region = text[start_off:end_off]
            count = region.count(target)
            if count == 0:
                # A target absent from the declared window but present EXACTLY ONCE
                # in the file is applied at that occurrence and the move is reported
                # in `relocated`: a mis-measured window used to burn a -32009 round
                # trip. Multiple occurrences stay ambiguous and keep -32009 below.
                outside_all = self._occurrence_details(text, target, 0)
                if len(outside_all) == 1:
                    at = text.find(target)
                    text = text[:at] + replacement + text[at + len(target):]
                    entry: Dict[str, Any] = {"hunk": index, "actualLine": outside_all[0]["line"]}
                    try:
                        declared_start = int(hunk.get("startLine") or 0)
                    except (TypeError, ValueError):
                        declared_start = 0
                    try:
                        declared_end = int(hunk.get("endLine") or 0)
                    except (TypeError, ValueError):
                        declared_end = 0
                    if declared_start > 0:
                        entry["declaredStart"] = declared_start
                    if declared_end > 0:
                        entry["declaredEnd"] = declared_end
                    relocated.append(entry)
                    continue
                data: Dict[str, Any] = {"reason": "target_not_found", "hunk": index}
                # Wire 1.7.0: a miss is actionable. If the target exists in the file
                # but outside the requested window, say where it is; otherwise name
                # the nearest resembling lines and the window that would hold them.
                outside = self._occurrence_details(text, target, 0)
                if outside:
                    data["occurrences"] = outside
                    data["suggestedWindow"] = self._suggested_window(text, target, outside[0]["line"])
                else:
                    nearest, window = self._nearest_line_matches(text, target)
                    if nearest:
                        data["nearest"] = nearest
                        data["suggestedWindow"] = window
                raise OumvError(
                    RESOURCE_NOT_FOUND,
                    f"RESOURCE_NOT_FOUND: hunk {index} target does not occur in the file",
                    data,
                )
            if count > 1 and not hunk.get("replaceAll"):
                lines: List[int] = []
                pos = 0
                while len(lines) < 5:
                    found = region.find(target, pos)
                    if found < 0:
                        break
                    lines.append(1 + region.count("\n", 0, found))
                    pos = found + len(target)
                raise OumvError(
                    VALIDATION_FAILED,
                    f"VALIDATION_FAILED: hunk {index} target occurs {count} times; narrow it with startLine/endLine or set replaceAll",
                    {"reason": "target_not_unique", "hunk": index, "count": count, "lines": lines},
                )
            if hunk.get("replaceAll"):
                region = region.replace(target, replacement)
            else:
                region = region.replace(target, replacement, 1)
            text = text[:start_off] + region + text[end_off:]
        return text, relocated

    @staticmethod
    def _suggested_window(text: str, target: str, line: int) -> Dict[str, int]:
        """A 1-based inclusive line window bracketing one match (wire 1.7.0)."""
        line_count = text.count("\n") + 1
        return {
            "startLine": max(1, line - 3),
            "endLine": min(line_count, line + target.count("\n") + 2),
        }

    @staticmethod
    def _occurrence_details(region: str, target: str, line_offset: int) -> List[Dict[str, Any]]:
        """Up to five `{line, text}` matches, absolute 1-based, in file order.

        Mirrors the Go `occurrenceDetails`: each entry quotes the full line
        containing the match (trimmed, capped at 200 chars) so a caller can retry
        with a scoped hunk without another read.
        """
        details: List[Dict[str, Any]] = []
        if not target:
            return details
        offset = 0
        while len(details) < 5:
            found = region.find(target, offset)
            if found < 0:
                break
            line = line_offset + 1 + region.count("\n", 0, found)
            line_start = region.rfind("\n", 0, found) + 1
            line_end = region.find("\n", found)
            if line_end < 0:
                line_end = len(region)
            text = region[line_start:line_end].strip()
            if len(text) > 200:
                text = text[:200]
            details.append({"line": line, "text": text})
            offset = found + len(target)
        return details

    @classmethod
    def _nearest_line_matches(
        cls, text: str, target: str
    ) -> "tuple[List[Dict[str, Any]], Optional[Dict[str, int]]]":
        """Finds up to five lines resembling a missing hunk target (wire 1.7.0).

        Probes with up to three of the longest distinct target lines (>= 6 chars,
        non-comment). Scoring: exact line > substring containment > a shared
        prefix of at least six characters. The suggested window brackets the best
        match so a retry can be scoped in one call.
        """
        probes: List[str] = []
        for line in target.split("\n"):
            trimmed = line.strip()
            if len(trimmed) >= 6 and not trimmed.startswith("//"):
                probes.append(trimmed)
        if not probes:
            return [], None
        probes.sort(key=len, reverse=True)
        probes = probes[:3]

        matches: List[Dict[str, Any]] = []
        for index, line in enumerate(text.split("\n")):
            trimmed = line.strip()
            if not trimmed:
                continue
            score = 0
            for probe in probes:
                if trimmed == probe:
                    current = 4
                elif probe in trimmed or trimmed in probe:
                    current = 3
                elif cls._common_prefix_len(trimmed, probe) >= 6:
                    current = 2
                else:
                    current = 0
                if current > score:
                    score = current
            if score == 0:
                continue
            matches.append({"line": index + 1, "text": trimmed[:200], "score": score})
        if not matches:
            return [], None
        matches.sort(key=lambda item: (-item["score"], item["line"]))
        nearest = [{"line": match["line"], "text": match["text"]} for match in matches[:5]]
        return nearest, cls._suggested_window(text, target, nearest[0]["line"])

    @staticmethod
    def _occ_conflict_diff(expected_text: str, actual_text: str, max_lines: int = 20) -> Dict[str, Any]:
        """Compact 1-based line diff summary for OCC -32001 error payloads (<=20 lines / 2048 chars)."""
        exp_lines = expected_text.replace("\r\n", "\n").split("\n")
        act_lines = actual_text.replace("\r\n", "\n").split("\n")
        limit = max(len(exp_lines), len(act_lines))
        changed_lines: List[int] = []
        diff_lines: List[str] = []
        for idx in range(limit):
            has_exp = idx < len(exp_lines)
            has_act = idx < len(act_lines)
            exp = exp_lines[idx] if has_exp else ""
            act = act_lines[idx] if has_act else ""
            if has_exp and has_act and exp == act:
                continue
            line_no = idx + 1
            changed_lines.append(line_no)
            if len(diff_lines) < max_lines:
                if has_exp and has_act:
                    diff_lines.append(f"L{line_no}: -{exp[:120]} | +{act[:120]}")
                elif not has_exp:
                    diff_lines.append(f"L{line_no}: +{act[:120]}")
                else:
                    diff_lines.append(f"L{line_no}: -{exp[:120]}")
        compact = "\n".join(diff_lines)
        if len(compact) > 2048:
            compact = compact[:2033] + "\n...(truncated)"
        return {"changedLines": changed_lines, "compactDiff": compact}

    @staticmethod
    def _common_prefix_len(a: str, b: str) -> int:
        """Counts the leading characters two strings share."""
        limit = min(len(a), len(b))
        index = 0
        while index < limit and a[index] == b[index]:
            index += 1
        return index

    def _apply_edit_batch(self, edits: List[Any]) -> Dict[str, Any]:
        """Multi-file atomic applyEdit (wire 1.5.0, spec §4.3).

        Every item is jail-, version- and syntax-checked before the first write; a
        write failure restores the files already written and answers -32603 with
        `data.rolledBack`, so a batch never leaves a half-applied tree behind.
        """
        if len(edits) > 16:
            raise OumvError(
                VALIDATION_FAILED,
                "VALIDATION_FAILED: edits must hold 1..16 items",
                {"reason": "batch_size", "count": len(edits)},
            )
        root = self._project_root_abs()
        staged: List[Dict[str, Any]] = []
        seen: Dict[str, int] = {}

        for index, raw in enumerate(edits):
            item = raw or {}
            rel = str(item.get("path") or "").strip()

            def fail(err: OumvError) -> None:
                data = dict(err.data or {})
                data["editIndex"] = index
                if rel:
                    data["path"] = rel
                err.data = data
                raise err

            if not rel:
                fail(OumvError(VALIDATION_FAILED, "VALIDATION_FAILED: path is required", {"reason": "path_required"}))
            abs_path = self._resolve_project_file(rel)
            if abs_path is None:
                fail(OumvError(SECURITY_VIOLATION, f"SECURITY_VIOLATION: path traversal blocked: {rel}"))
            key = os.path.realpath(abs_path)
            if key in seen:
                fail(
                    OumvError(
                        VALIDATION_FAILED,
                        f"VALIDATION_FAILED: duplicate path in batch (also item {seen[key]})",
                        {"reason": "duplicate_path"},
                    )
                )
            seen[key] = index

            mode = str(item.get("mode") or "replace").lower()
            try:
                self._require_mode_for_scoped_fields(item)
            except OumvError as err:
                fail(err)
            if mode not in ("replace", "create", "patch"):
                fail(
                    OumvError(
                        UNSUPPORTED_CAPABILITY,
                        f"UNSUPPORTED_CAPABILITY: applyEdit batch mode {mode!r} (only replace/create/patch are atomic)",
                        {"reason": "unknown_mode"},
                    )
                )
            expected_version = item.get("expectedVersion")

            if mode == "create":
                replacement = item.get("replacement")
                if replacement is None:
                    fail(
                        OumvError(
                            VALIDATION_FAILED,
                            "VALIDATION_FAILED: replacement is required for mode=create",
                            {"reason": "replacement_required"},
                        )
                    )
                if expected_version:
                    fail(
                        OumvError(
                            VALIDATION_FAILED,
                            "VALIDATION_FAILED: expectedVersion must be omitted for mode=create",
                            {"reason": "create_forbids_version"},
                        )
                    )
                if os.path.exists(abs_path):
                    fail(
                        OumvError(
                            CONFLICT_DETECTED,
                            "CONFLICT_DETECTED: file already exists; use mode=replace with its version",
                            {"reason": "file_exists"},
                        )
                    )
                content = str(replacement)
                syntax = self._syntax_check(abs_path, content)
                if syntax["status"] == "failed":
                    fail(
                        OumvError(
                            SYNTAX_ERROR,
                            f"SYNTAX_ERROR: edit rejected ({syntax['tool']}): {syntax['error']}",
                            {"syntaxCheck": syntax},
                        )
                    )
                staged.append(
                    {"abs_path": abs_path, "rel": os.path.relpath(abs_path, root), "content": content,
                     "previous": None, "created": True, "hunksApplied": 0, "expectedVersion": None}
                )
                continue

            if not os.path.isfile(abs_path):
                fail(OumvError(RESOURCE_NOT_FOUND, f"RESOURCE_NOT_FOUND: {rel}"))
            with open(abs_path, "rb") as handle:
                previous = handle.read()
            current_version = "sha256:" + hashlib.sha256(previous).hexdigest()
            if not expected_version:
                fail(
                    OumvError(
                        VALIDATION_FAILED,
                        "VALIDATION_FAILED: expectedVersion is required to edit an existing file",
                        {"reason": "expected_version_required", "current": current_version},
                    )
                )
            if expected_version != current_version:
                fail(
                    OumvError(
                        CONFLICT_DETECTED,
                        f"CONFLICT_DETECTED: version mismatch: expected {expected_version}, current is {current_version}",
                        {"reason": "version_mismatch", "expected": expected_version, "current": current_version},
                    )
                )

            hunks_applied = 0
            if mode == "patch":
                hunks = item.get("hunks")
                if not isinstance(hunks, list) or not hunks:
                    fail(
                        OumvError(
                            VALIDATION_FAILED,
                            "VALIDATION_FAILED: hunks is required for mode=patch",
                            {"reason": "hunks_required"},
                        )
                    )
                try:
                    content, _relocated = self._splice_hunks(previous.decode("utf-8"), hunks)
                except OumvError as exc:
                    fail(exc)
                hunks_applied = len(hunks)
            else:
                replacement = item.get("replacement")
                if replacement is None:
                    fail(
                        OumvError(
                            VALIDATION_FAILED,
                            "VALIDATION_FAILED: replacement is required for mode=replace",
                            {"reason": "replacement_required"},
                        )
                    )
                content = str(replacement)

            syntax = self._syntax_check(abs_path, content)
            if syntax["status"] == "failed":
                fail(
                    OumvError(
                        SYNTAX_ERROR,
                        f"SYNTAX_ERROR: edit rejected ({syntax['tool']}): {syntax['error']}",
                        {"syntaxCheck": syntax},
                    )
                )
            staged.append(
                {"abs_path": abs_path, "rel": os.path.relpath(abs_path, root), "content": content,
                 "previous": previous, "created": False, "hunksApplied": hunks_applied,
                 "expectedVersion": expected_version}
            )

        # Hold every affected lock for the re-check and the write phase, acquired
        # in sorted order so two concurrent batches cannot deadlock. The staging
        # read happened before the locks were held, so the OCC version and the
        # create-target absence are re-checked here.
        with ExitStack() as stack:
            for edit in sorted(staged, key=lambda entry: entry["abs_path"]):
                stack.enter_context(self._file_lock(edit["abs_path"]))

            for index, edit in enumerate(staged):
                if edit["created"]:
                    if os.path.exists(edit["abs_path"]):
                        raise OumvError(
                            CONFLICT_DETECTED,
                            "CONFLICT_DETECTED: file already exists; use mode=replace with its version",
                            {"reason": "file_exists", "editIndex": index, "path": edit["rel"]},
                        )
                    continue
                try:
                    with open(edit["abs_path"], "rb") as handle:
                        current = handle.read()
                except OSError as exc:
                    raise OumvError(
                        RESOURCE_NOT_FOUND,
                        f"RESOURCE_NOT_FOUND: {edit['rel']}",
                        {"reason": "resource_not_found", "editIndex": index, "path": edit["rel"]},
                    ) from exc
                current_version = "sha256:" + hashlib.sha256(current).hexdigest()
                if current_version != edit["expectedVersion"]:
                    raise OumvError(
                        CONFLICT_DETECTED,
                        f"CONFLICT_DETECTED: version mismatch: expected {edit['expectedVersion']}, "
                        f"current is {current_version}",
                        {
                            "reason": "version_mismatch",
                            "expected": edit["expectedVersion"],
                            "current": current_version,
                            "editIndex": index,
                            "path": edit["rel"],
                        },
                    )
                edit["previous"] = current

            written: List[Dict[str, Any]] = []
            for index, edit in enumerate(staged):
                try:
                    if edit["created"]:
                        os.makedirs(os.path.dirname(edit["abs_path"]) or root, exist_ok=True)
                    self._atomic_write(edit["abs_path"], edit["content"])
                    written.append(edit)
                except OSError as exc:
                    failures: List[str] = []
                    for done in reversed(written):
                        try:
                            if done["created"]:
                                os.remove(done["abs_path"])
                            elif done["previous"] is not None:
                                # The rollback is atomic too: a reader never sees
                                # a half-restored file.
                                self._atomic_write(done["abs_path"], done["previous"])
                        except OSError as restore_exc:
                            failures.append(f"{done['rel']}: {restore_exc}")
                    data: Dict[str, Any] = {
                        "editIndex": index,
                        "path": edit["rel"],
                        "rolledBack": bool(written) and not failures,
                    }
                    if failures:
                        data["rollbackErrors"] = failures
                    raise OumvError(INTERNAL_ERROR, f"failed to persist edit: {exc}", data) from exc

        results = []
        for edit in staged:
            entry: Dict[str, Any] = {
                "path": edit["rel"],
                "newVersion": "sha256:" + hashlib.sha256(edit["content"].encode("utf-8")).hexdigest(),
            }
            if edit["created"]:
                entry["created"] = True
            if edit["hunksApplied"]:
                entry["hunksApplied"] = edit["hunksApplied"]
            results.append(entry)
        return {"status": "APPLIED", "edits": results}

    @staticmethod
    def _hunk_window(text: str, hunk: Dict[str, Any], index: int) -> "tuple[int, int]":
        """Byte range a hunk searches, from 1-based inclusive startLine/endLine."""
        start_line = hunk.get("startLine")
        end_line = hunk.get("endLine")
        if not start_line and not end_line:
            return 0, len(text)
        lines = text.split("\n")
        start = max(1, int(start_line or 1))
        end = int(end_line or len(lines))
        if start > len(lines):
            start = len(lines)
        if end > len(lines):
            end = len(lines)
        if end < start:
            raise OumvError(
                VALIDATION_FAILED,
                "VALIDATION_FAILED: endLine precedes startLine",
                {"reason": "inverted_line_range", "hunk": index},
            )
        offsets = [0]
        for line in lines[:-1]:
            offsets.append(offsets[-1] + len(line) + 1)
        return offsets[start - 1], offsets[end - 1] + len(lines[end - 1])

    def _create_source_file(self, *, path: str, replacement: Optional[str], expected_version: Optional[str]) -> Dict[str, Any]:
        """mode=create (spec §4.3): write a file that must not exist yet."""
        if not path or not str(path).strip():
            raise OumvError(VALIDATION_FAILED, "VALIDATION_FAILED: path is required")
        if expected_version:
            raise OumvError(
                VALIDATION_FAILED,
                "VALIDATION_FAILED: expectedVersion must be omitted for mode=create",
                {"reason": "create_forbids_version"},
            )
        if replacement is None:
            raise OumvError(
                VALIDATION_FAILED,
                "VALIDATION_FAILED: replacement is required for mode=create",
                {"reason": "replacement_required"},
            )
        root = self._project_root_abs()
        # The same real-path jail as reads: a create through a symlinked directory
        # must not write outside the workspace.
        resolved = self._resolve_project_file(str(path))
        if not resolved:
            raise OumvError(VALIDATION_FAILED, "VALIDATION_FAILED: path is required")
        candidate = resolved
        if os.path.exists(candidate):
            raise OumvError(
                CONFLICT_DETECTED,
                "CONFLICT_DETECTED: file already exists; use mode=replace with its version",
                {"reason": "file_exists"},
            )
        syntax = self._checked_syntax(candidate, str(replacement))
        os.makedirs(os.path.dirname(candidate) or root, exist_ok=True)
        with self._file_lock(candidate):
            if os.path.exists(candidate):
                raise OumvError(
                    CONFLICT_DETECTED,
                    "CONFLICT_DETECTED: file already exists; use mode=replace with its version",
                    {"reason": "file_exists"},
                )
            self._atomic_write(candidate, str(replacement))
        version = "sha256:" + hashlib.sha256(str(replacement).encode("utf-8")).hexdigest()
        return {
            "status": "APPLIED",
            "path": os.path.relpath(candidate, root),
            "newVersion": version,
            "syntaxCheck": syntax,
            "created": True,
        }

    def _delete_source_file(self, *, path: str, replacement: Optional[str], expected_version: Optional[str]) -> Dict[str, Any]:
        """mode=delete (spec §4.3): remove a file guarded by OCC."""
        abs_path, _ = self._removal_paths(mode="delete", path=path, rename_to=None, replacement=replacement)
        with self._file_lock(abs_path):
            self._check_removal(mode="delete", path=path, abs_source=abs_path, expected_version=expected_version)
            os.remove(abs_path)
        return {"status": "APPLIED", "path": path, "syntaxCheck": {"status": "skipped"}, "deleted": True}

    def _removal_paths(
        self, *, mode: str, path: Optional[str], rename_to: Optional[str], replacement: Optional[str]
    ) -> "tuple[str, Optional[str]]":
        """Validates delete/rename arguments and resolves their paths inside the jail."""
        if mode == "rename" and (not rename_to or not str(rename_to).strip()):
            raise OumvError(
                VALIDATION_FAILED,
                "VALIDATION_FAILED: renameTo is required for mode=rename",
                {"reason": "rename_to_required"},
            )
        if replacement not in (None, ""):
            raise OumvError(
                VALIDATION_FAILED,
                f"VALIDATION_FAILED: replacement must be omitted for mode={mode}",
                {"reason": "replacement_forbidden"},
            )
        abs_source = self._resolve_project_file(path or "")
        if abs_source is None:
            raise OumvError(SECURITY_VIOLATION, f"SECURITY_VIOLATION: path traversal blocked: {path}")
        if mode != "rename":
            return abs_source, None
        abs_target = self._resolve_project_file(str(rename_to))
        if abs_target is None:
            raise OumvError(SECURITY_VIOLATION, f"SECURITY_VIOLATION: path traversal blocked: {rename_to}")
        return abs_source, abs_target

    def _check_removal(
        self,
        *,
        mode: str,
        path: Optional[str],
        abs_source: str,
        expected_version: Optional[str],
        rename_to: Optional[str] = None,
        abs_target: Optional[str] = None,
    ) -> None:
        """Existence and OCC guards of delete/rename; applyEdit runs them under the file lock."""
        if not os.path.isfile(abs_source):
            raise OumvError(RESOURCE_NOT_FOUND, f"RESOURCE_NOT_FOUND: {path}")
        if abs_target is not None and os.path.exists(abs_target):
            raise OumvError(
                CONFLICT_DETECTED,
                "CONFLICT_DETECTED: rename target already exists",
                {"reason": "target_exists", "renameTo": rename_to},
            )
        if not expected_version:
            raise OumvError(
                VALIDATION_FAILED,
                f"VALIDATION_FAILED: expectedVersion is required to {mode} a file",
                {"reason": "expected_version_required", "path": path},
            )
        current_version = self._hash_bytes(self._read_existing(path or "", abs_source, True))
        if expected_version != current_version:
            raise OumvError(
                CONFLICT_DETECTED,
                f"CONFLICT_DETECTED: OCC version mismatch on {mode}",
                {"reason": "version_mismatch", "expected": expected_version, "current": current_version},
            )

    def _rename_source_file(
        self, *, path: str, rename_to: Optional[str], replacement: Optional[str], expected_version: Optional[str]
    ) -> Dict[str, Any]:
        """mode=rename (spec §4.3): move a file; both paths stay inside the jail."""
        abs_source, abs_target = self._removal_paths(
            mode="rename", path=path, rename_to=rename_to, replacement=replacement
        )
        # Sorted like the batch write phase, so opposite renames cannot deadlock.
        with ExitStack() as stack:
            for locked in sorted({abs_source, abs_target}):
                stack.enter_context(self._file_lock(locked))
            self._check_removal(
                mode="rename", path=path, abs_source=abs_source, rename_to=rename_to,
                abs_target=abs_target, expected_version=expected_version,
            )
            os.makedirs(os.path.dirname(abs_target) or self._project_root_abs(), exist_ok=True)
            os.rename(abs_source, abs_target)
        return {
            "status": "APPLIED",
            "path": path,
            "newPath": str(rename_to),
            "syntaxCheck": {"status": "skipped"},
        }

    def _render_symbol(self, path: Optional[str], current_bytes: bytes, symbol: Optional[str], replacement: str) -> str:
        """Text mode=symbol would write; shared by applyEdit and previewEdit."""
        if not symbol or not str(symbol).strip():
            raise OumvError(
                VALIDATION_FAILED,
                "VALIDATION_FAILED: symbol is required for mode=symbol",
                {"reason": "symbol_required"},
            )
        source = current_bytes.decode("utf-8", errors="replace")
        try:
            tree = ast.parse(source)
        except SyntaxError as e:
            raise OumvError(SYNTAX_ERROR, f"SYNTAX_ERROR: cannot parse {path}: {e}")

        def names(node: Any) -> bool:
            return isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == symbol

        target = None
        for node in tree.body:
            if names(node):
                target = node
                break
            if isinstance(node, ast.ClassDef):
                for child in node.body:
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name == symbol:
                        target = child
                        break
                if target is not None:
                    break
        if target is None:
            raise OumvError(RESOURCE_NOT_FOUND, f"RESOURCE_NOT_FOUND: symbol {symbol!r} not found in {path}")

        start = min([d.lineno for d in getattr(target, "decorator_list", [])] or [target.lineno])
        end = target.end_lineno or target.lineno
        lines = source.splitlines()
        indent = lines[start - 1][: len(lines[start - 1]) - len(lines[start - 1].lstrip())]
        replacement_lines = replacement.splitlines()
        if indent and replacement_lines and not replacement_lines[0].startswith(indent):
            replacement_lines = [indent + line for line in replacement_lines]
        patched_source = "\n".join(lines[: start - 1] + replacement_lines + lines[end:])
        if source.endswith("\n"):
            patched_source += "\n"
        return patched_source

    def _apply_symbol_edit(
        self, *, path: str, symbol: Optional[str], replacement: str, expected_version: Optional[str]
    ) -> Dict[str, Any]:
        """mode=symbol (spec §4.3): replace one Python function/method/class range."""
        if not symbol or not str(symbol).strip():
            raise OumvError(
                VALIDATION_FAILED,
                "VALIDATION_FAILED: symbol is required for mode=symbol",
                {"reason": "symbol_required"},
            )
        abs_path = self._resolve_project_file(path or "")
        if abs_path is None:
            raise OumvError(SECURITY_VIOLATION, f"SECURITY_VIOLATION: path traversal blocked: {path}")
        if not os.path.isfile(abs_path):
            raise OumvError(RESOURCE_NOT_FOUND, f"RESOURCE_NOT_FOUND: {path}")
        with open(abs_path, "rb") as f:
            current_bytes = f.read()
        current_version = "sha256:" + hashlib.sha256(current_bytes).hexdigest()
        if not expected_version:
            raise OumvError(
                VALIDATION_FAILED,
                "VALIDATION_FAILED: expectedVersion is required to edit a symbol",
                {"reason": "expected_version_required", "path": path},
            )
        if expected_version != current_version:
            raise OumvError(CONFLICT_DETECTED, "CONFLICT_DETECTED: OCC version mismatch")

        patched_source = self._render_symbol(path, current_bytes, symbol, replacement)
        syntax_check = self._checked_syntax(abs_path, patched_source)

        backup_path = None
        try:
            backup_dir = os.path.join(self._project_root_abs(), ".tokensafe", "backups")
            os.makedirs(backup_dir, exist_ok=True)
            digest = hashlib.sha256(current_bytes).hexdigest()[:8]
            backup_path = os.path.join(backup_dir, f"{digest}_{os.path.basename(abs_path)}.bak")
            with open(backup_path, "wb") as f:
                f.write(current_bytes)
        except Exception:
            backup_path = None

        with self._file_lock(abs_path):
            with open(abs_path, "rb") as handle:
                fresh_bytes = handle.read()
            fresh = "sha256:" + hashlib.sha256(fresh_bytes).hexdigest()
            if fresh != expected_version:
                diff_info = self._occ_conflict_diff(patched_source, fresh_bytes.decode("utf-8", errors="replace"))
                raise OumvError(
                    CONFLICT_DETECTED,
                    "CONFLICT_DETECTED: OCC version mismatch",
                    {"reason": "version_mismatch", "expected": expected_version, "current": fresh, **diff_info},
                )
            self._atomic_write(abs_path, patched_source)
        new_version = "sha256:" + hashlib.sha256(patched_source.encode("utf-8")).hexdigest()
        result: Dict[str, Any] = {
            "status": "APPLIED",
            "path": path,
            "symbol": symbol,
            "newVersion": new_version,
            "syntaxCheck": syntax_check,
        }
        if backup_path:
            result["backupPath"] = backup_path
        return result

    # ---- OCC source editing (real file edits, no fabricated versions) ----

    def _project_root_abs(self) -> str:
        # Canonical root: a symlinked checkout (macOS /var → /private/var) must not
        # leak `../../..` into reported paths.
        return os.path.realpath(os.path.abspath(self.discovery.project_root or os.getcwd()))

    def _resolve_project_file(self, path: str) -> Optional[str]:
        """Resolves a project-relative path inside the project root boundary.

        The jail is on real paths: a symlink inside the workspace that points
        outside it is a security violation, never a read.
        """
        if not path:
            return None
        root_abs = self._project_root_abs()
        abs_path = os.path.normpath(os.path.join(root_abs, path))
        # Lexical containment first: normpath has already collapsed `..`.
        if abs_path != root_abs and not abs_path.startswith(root_abs + os.sep):
            raise OumvError(
                SECURITY_VIOLATION,
                f"SECURITY_VIOLATION: path traversal blocked: {path}",
                {"reason": "path_traversal"},
            )
        rel = os.path.relpath(abs_path, root_abs)
        segments = [] if rel == os.curdir else rel.split(os.sep)
        # Resolve one component at a time with lstat: a *dangling* symlink is
        # followed to its real target instead of being treated as a missing tail
        # and re-appended lexically (`escape -> outside`, then `escape/new.py`).
        current = root_abs
        index = 0
        symlink_hops = 0
        while index < len(segments):
            candidate = os.path.join(current, segments[index])
            try:
                info = os.lstat(candidate)
            except FileNotFoundError:
                # Missing tail: none of the remaining components can be a link.
                current = candidate
                index += 1
                while index < len(segments):
                    current = os.path.join(current, segments[index])
                    index += 1
                break
            except OSError as error:
                raise OumvError(
                    SECURITY_VIOLATION,
                    f"SECURITY_VIOLATION: cannot resolve {path}: {error}",
                    {"reason": "path_traversal"},
                ) from error
            if stat.S_ISLNK(info.st_mode):
                symlink_hops += 1
                if symlink_hops > 40:
                    raise OumvError(
                        SECURITY_VIOLATION,
                        f"SECURITY_VIOLATION: symlink loop detected: {path}",
                        {"reason": "path_traversal"},
                    )
                target = os.readlink(candidate)
                if not os.path.isabs(target):
                    target = os.path.join(os.path.dirname(candidate), target)
                # realpath(strict=True) catches loops; fall back only on FileNotFoundError (dangling link).
                try:
                    current = os.path.realpath(target, strict=True)
                except FileNotFoundError:
                    current = os.path.realpath(target)
                except OSError as error:
                    raise OumvError(
                        SECURITY_VIOLATION,
                        f"SECURITY_VIOLATION: cannot resolve symlink {path}: {error}",
                        {"reason": "path_traversal"},
                    ) from error
            else:
                current = candidate
            index += 1
        real_path = os.path.normpath(current)
        if real_path == root_abs or real_path.startswith(root_abs + os.sep):
            if is_sensitive_path(real_path) or is_sensitive_path(abs_path):
                raise OumvError(
                    SECURITY_VIOLATION,
                    f"SECURITY_VIOLATION: access to a credential file is blocked: {path}",
                    {"reason": "sensitive_path"},
                )
            return real_path
        raise OumvError(
            SECURITY_VIOLATION,
            f"SECURITY_VIOLATION: path traversal blocked: {path}",
            {"reason": "path_traversal"},
        )

    _lock_guard = threading.Lock()
    _lock_registry: Dict[str, Any] = {}

    @contextmanager
    def _file_lock(self, abs_path: str):
        """Serialises a read-check-write across threads and processes using the canonical lock."""
        lock_path = lock_path_for_file(abs_path)
        key = os.path.basename(lock_path)
        with type(self)._lock_guard:
            thread_lock = type(self)._lock_registry.setdefault(key, threading.Lock())
        thread_lock.acquire()
        try:
            with acquire_lockfile(lock_path, timeout_seconds=5.0, stale_seconds=60.0):
                yield
        finally:
            thread_lock.release()

    @staticmethod
    def _atomic_write(abs_path: str, content: Union[str, bytes]) -> None:
        """Same-directory temp file + os.replace, preserving existing file mode."""
        directory = os.path.dirname(abs_path) or "."
        os.makedirs(directory, exist_ok=True)
        existing_mode: Optional[int] = None
        try:
            existing_mode = stat.S_IMODE(os.stat(abs_path).st_mode)
        except OSError:
            existing_mode = None
        fd, tmp = tempfile.mkstemp(prefix=".tokensafe-", suffix=".tmp", dir=directory)
        try:
            if isinstance(content, bytes):
                with os.fdopen(fd, "wb") as handle:
                    handle.write(content)
                    handle.flush()
                    os.fsync(handle.fileno())
            else:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(content)
                    handle.flush()
                    os.fsync(handle.fileno())
            if existing_mode is not None:
                try:
                    os.chmod(tmp, existing_mode)
                except OSError:
                    pass
            os.replace(tmp, abs_path)
        finally:
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass

    def _file_version(self, path: Optional[str]) -> Optional[str]:
        abs_path = self._resolve_project_file(path or "")
        if not abs_path or not os.path.isfile(abs_path):
            return None
        with open(abs_path, "rb") as f:
            return "sha256:" + hashlib.sha256(f.read()).hexdigest()

    @staticmethod
    def _syntax_check(abs_path: str, content: str) -> Dict[str, Any]:
        """Pre-flight syntax validation; uncheckable languages are honestly 'skipped'."""
        ext = os.path.splitext(abs_path)[1].lower()
        if ext == ".py":
            try:
                ast.parse(content)
                return {"status": "passed", "tool": "python-ast"}
            except SyntaxError as e:
                return {"status": "failed", "tool": "python-ast", "error": f"line {e.lineno}: {e.msg}"}
        if ext in (".js", ".mjs", ".cjs"):
            node_bin = shutil.which("node")
            if not node_bin:
                return {"status": "skipped", "tool": "node-check", "error": "node not found on PATH"}
            tmp_fd, tmp_path = tempfile.mkstemp(suffix=ext, prefix="tokensafe_syntax_")
            try:
                with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
                    f.write(content)
                proc = subprocess.run(
                    [node_bin, "--check", tmp_path],
                    capture_output=True, text=True, timeout=3.0,
                )
                if proc.returncode == 0:
                    return {"status": "passed", "tool": "node --check"}
                err = (proc.stderr or proc.stdout or "").strip().splitlines()
                return {"status": "failed", "tool": "node --check", "error": err[0] if err else "syntax check failed"}
            except Exception as e:
                return {"status": "skipped", "tool": "node-check", "error": str(e)}
            finally:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
        return {"status": "skipped", "tool": "none", "error": f"no syntax checker for {ext or 'unknown extension'}"}

    def _checked_syntax(self, abs_path: str, content: str) -> Dict[str, Any]:
        """Syntax pre-flight that refuses the edit when the check fails."""
        syntax_check = self._syntax_check(abs_path, content)
        if syntax_check["status"] == "failed":
            raise OumvError(
                SYNTAX_ERROR,
                f"SYNTAX_ERROR: edit rejected ({syntax_check['tool']}): {syntax_check['error']}",
                data={"syntaxCheck": syntax_check},
            )
        return syntax_check

    def _apply_source_edit(
        self,
        path: str,
        symbol: Optional[str],
        replacement: str,
        expected_version: Optional[str],
    ) -> Dict[str, Any]:
        """Real OCC workspace edit: boundary check, version check, syntax pre-flight, backup, write."""
        if not path or not isinstance(replacement, str):
            raise OumvError(VALIDATION_FAILED, "VALIDATION_FAILED: 'path' and 'replacement' are required for source edits")

        root_abs = self._project_root_abs()
        abs_path = self._resolve_project_file(path)
        if abs_path is None:
            raise OumvError(SECURITY_VIOLATION, f"SECURITY_VIOLATION: path traversal blocked: {path}")
        if not os.path.isfile(abs_path):
            raise OumvError(RESOURCE_NOT_FOUND, f"RESOURCE_NOT_FOUND: {path}")

        with open(abs_path, "rb") as f:
            current_bytes = f.read()
        current_version = "sha256:" + hashlib.sha256(current_bytes).hexdigest()

        # Mandatory OCC: an edit of an existing file must name the version it was
        # based on, otherwise a blind write can clobber a concurrent change.
        if not expected_version:
            raise OumvError(
                VALIDATION_FAILED,
                "VALIDATION_FAILED: expectedVersion is required to edit an existing file — "
                "call oumv/getSource (or observe L3) and pass its version",
                data={"path": path, "current": current_version},
            )
        if expected_version != current_version:
            diff_info = self._occ_conflict_diff(str(replacement), current_bytes.decode("utf-8", errors="replace"))
            raise OumvError(
                CONFLICT_DETECTED,
                f"CONFLICT_DETECTED: OCC version mismatch: expected {expected_version}, current is {current_version}",
                {"reason": "version_mismatch", "expected": expected_version, "current": current_version, **diff_info},
            )

        syntax_check = self._checked_syntax(abs_path, replacement)

        backup_path = None
        try:
            backup_dir = os.path.join(root_abs, ".tokensafe", "backups")
            os.makedirs(backup_dir, exist_ok=True)
            digest = hashlib.sha256(current_bytes).hexdigest()[:8]
            backup_path = os.path.join(backup_dir, f"{digest}_{os.path.basename(abs_path)}.bak")
            with open(backup_path, "wb") as f:
                f.write(current_bytes)
        except Exception:
            backup_path = None

        with self._file_lock(abs_path):
            with open(abs_path, "rb") as handle:
                fresh_bytes = handle.read()
            fresh = "sha256:" + hashlib.sha256(fresh_bytes).hexdigest()
            if fresh != expected_version:
                diff_info = self._occ_conflict_diff(str(replacement), fresh_bytes.decode("utf-8", errors="replace"))
                raise OumvError(
                    CONFLICT_DETECTED,
                    f"CONFLICT_DETECTED: OCC version mismatch: expected {expected_version}, current is {fresh}",
                    {"reason": "version_mismatch", "expected": expected_version, "current": fresh, **diff_info},
                )
            self._atomic_write(abs_path, replacement)

        new_version = "sha256:" + hashlib.sha256(replacement.encode("utf-8")).hexdigest()
        # §4.6: `version` is a deprecated alias that must be accepted but never
        # emitted; `mode` was never in the response schema.
        result = {
            "status": "APPLIED",
            "path": path,
            "newVersion": new_version,
            "syntaxCheck": syntax_check,
        }
        if symbol:
            result["symbol"] = symbol
        if backup_path:
            result["backupPath"] = backup_path
            result["rollbackHint"] = f"Previous content backed up at {backup_path}"
        return result

    async def _verify_in_sandbox(self, kwargs: Dict[str, Any]) -> Dict[str, Any]:
        """Runs every verify step inside ONE transaction the adopter controls.

        Spec §4.5: the runtime does not own the application's ORM session, so the
        adopter supplies `sandbox_run(dispatch)`; that hook opens the transaction,
        runs the whole dispatch inside it and always rolls it back. `rolledBack` is
        true only when the hook reports it — never inferred from an engine event.
        """
        if not self._action_executor:
            raise OumvError(
                -32008,
                "RUNTIME_UNAVAILABLE: no application executor is mounted for verification",
            )

        steps = kwargs.get("steps") or []
        requests: List[Dict[str, Any]] = []
        if isinstance(steps, list) and steps:
            for step in steps:
                step = step or {}
                target = str(step.get("target") or "")
                parts = target.strip().split(" ", 1)
                if len(parts) == 2:
                    method, path = parts[0].upper(), parts[1]
                else:
                    method, path = "POST", parts[0] if parts else target
                requests.append(
                    {"target": target, "method": method, "path": path, "payload": step.get("payload"), "headers": None}
                )
        else:
            target = str(kwargs.get("target") or "")
            parts = target.strip().split(" ", 1)
            method = str(kwargs.get("method") or (parts[0].upper() if len(parts) == 2 else "POST"))
            path = parts[1] if len(parts) == 2 else (parts[0] if parts else target)
            requests.append(
                {
                    "target": target,
                    "method": method,
                    "path": path,
                    "payload": kwargs.get("payload"),
                    "headers": kwargs.get("headers"),
                }
            )

        self.db_sandbox.start_recording()
        try:
            if self._sandbox_executor is not None:
                # WSGI binding: the hook runs inside the worker thread that also
                # dispatches, so the app's session and the transaction share one
                # connection. One transaction for the whole request.
                results, total, outcome = await self._sandbox_executor(requests)
            else:
                captured: List[Dict[str, Any]] = []
                elapsed = {"total": 0.0}

                async def dispatch_all() -> List[Dict[str, Any]]:
                    steps_result, seconds = await self._dispatch_verify_steps(requests)
                    captured.extend(steps_result)
                    elapsed["total"] = seconds
                    return captured

                outcome = await self.db_sandbox.run(dispatch_all)
                results, total = captured, elapsed["total"]
        finally:
            queries = self.db_sandbox.stop_recording()

        rollback_verified = bool(outcome.rolled_back)
        rollback_status = "verified" if rollback_verified else "unverified"

        not_executed = ["external processes", "real network"]
        if not rollback_verified:
            not_executed.append("persistent database state")

        last = results[-1]
        payload: Dict[str, Any] = {
            "status": "passed" if all(step["status"] == "passed" for step in results) else "failed",
            "target": kwargs.get("target") or last["target"],
            "statusCode": last["statusCode"],
            "steps": results,
            "diff": {"stepCount": len(results), "status": last["statusCode"], "responseBody": last.get("responseBody")},
            "timings": {
                "t_action_ms": total,
                "t_schema_ms": 0.0,
                "t_propagation_ms": 0.0,
                "t_dom_ms": 0.0,
                "t_total_ms": total,
            },
            "durationMs": total,
            "scope": {
                "dispatch": "in-process",
                "checked": ["one sandbox window over the dispatched steps"],
                "notExecuted": not_executed,
                "notSupported": ["browser/DOM assertions"],
            },
            "rolledBack": rollback_verified,
            "rollbackStatus": rollback_status,
        }
        if (
            self.db_sandbox.has_engine()
            or self.db_sandbox.has_run_hook()
            or self._sandbox_executor is not None
        ):
            dialect = getattr(self.db_sandbox._engine, "dialect", None)  # noqa: SLF001 - evidence only
            payload["dbDiff"] = {
                "rollback": rollback_verified,
                "queries": int(outcome.queries) if outcome.queries is not None else len(queries),
                "driver": getattr(dialect, "name", None) or "app-hook",
            }
        if isinstance(steps, list) and steps:
            for step, result in zip(steps, results):
                self._fold_expect(result, (step or {}).get("expect"), result.get("responseBody"))
        return self._fold_expect(
            payload, kwargs.get("expect"), last.get("responseBody"), payload["diff"], steps=results if steps else None
        )

    @staticmethod
    def _fold_expect(
        verdict: Dict[str, Any],
        expect: Any,
        body: Any,
        state: Optional[Dict[str, Any]] = None,
        steps: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Evaluates `expect` and folds the outcome into a verify result or one of its steps."""
        transport = [step["transportStatus"] for step in steps] if steps else [verdict["status"]]
        assertion, mismatches = evaluate_expect(
            expect, status_code=int(verdict.get("statusCode") or 0), body=body, state=state
        )
        if any(step["assertionStatus"] == "failed" for step in steps or []):
            assertion = "failed"
        verdict["transportStatus"] = "passed" if all(item == "passed" for item in transport) else "failed"
        verdict["assertionStatus"] = assertion
        if mismatches:
            verdict["assertionMismatches"] = mismatches
        if assertion == "failed":
            verdict["status"] = "failed"
        return verdict

    async def _dispatch_verify_steps(
        self, requests: List[Dict[str, Any]]
    ) -> tuple[List[Dict[str, Any]], float]:
        """Dispatches dry-run steps in order; returns their results and total ms."""
        results: List[Dict[str, Any]] = []
        total = 0.0
        for request in requests:
            started = time.perf_counter()
            try:
                body, status_code = await self._action_executor(
                    path=request["path"] or "/",
                    method=request["method"] or "GET",
                    body=request["payload"],
                    headers=request["headers"] or {},
                    query_params={},
                    dry_run=True,
                )
            except Exception as exc:  # noqa: BLE001 - reported as a failed step
                body, status_code = {"error": str(exc)}, 500
            elapsed = (time.perf_counter() - started) * 1000.0
            total += elapsed
            results.append(
                {
                    "target": request["target"],
                    "statusCode": int(status_code),
                    "status": "passed" if status_code < 400 else "failed",
                    "responseBody": body,
                }
            )
        return results, total

    def set_ephemeral_executor(self, executor):
        """Registers an ephemeral DB/schema sandbox runner allowing real COMMITs (TS-INT-20)."""
        self._ephemeral_executor = executor

    async def handle_oumv_verify(self, **kwargs) -> Dict[str, Any]:
        """Verifies state/DOM assertions or simulated mutation diffs."""
        sandbox = kwargs.get("sandbox") or {}
        if isinstance(sandbox, dict) and sandbox.get("mode"):
            if sandbox.get("mode") == "ephemeral":
                eph = getattr(self, "_ephemeral_executor", None)
                if eph is None:
                    raise OumvError(
                        UNSUPPORTED_CAPABILITY,
                        "UNSUPPORTED_CAPABILITY: sandbox=ephemeral requires verify.sandboxEphemeral, "
                        "which this runtime does not advertise",
                        {"reason": "capability_not_advertised"},
                    )
                inner_kwargs = {k: v for k, v in kwargs.items() if k != "sandbox"}
                res = await eph(lambda: self.handle_oumv_verify(**inner_kwargs))
                if isinstance(res, dict):
                    res["rolledBack"] = False
                    res["rollbackStatus"] = "not_applicable"
                    res["dbDiff"] = {"rollback": False, "driver": "ephemeral"}
                return res
            if sandbox.get("mode") != "rollback":
                raise OumvError(
                    UNSUPPORTED_CAPABILITY,
                    f"UNSUPPORTED_CAPABILITY: sandbox mode {sandbox.get('mode')!r}",
                )
            # §4.5: the capability is advertised only when the adopter supplied the
            # transaction hook (see capabilities()); otherwise the refusal is -32006.
            if not (self._sandbox_executor is not None or self.db_sandbox.has_run_hook()):
                raise OumvError(
                    UNSUPPORTED_CAPABILITY,
                    "UNSUPPORTED_CAPABILITY: sandbox=rollback requires verify.sandboxRollback, "
                    "which this runtime does not advertise",
                    {"reason": "capability_not_advertised"},
                )
            return await self._verify_in_sandbox(kwargs)
        steps = kwargs.get("steps") or []
        if isinstance(steps, list) and steps:
            results: List[Dict[str, Any]] = []
            total = 0.0
            for step in steps:
                step = step or {}
                target = str(step.get("target") or "")
                parts = target.strip().split(" ", 1)
                if len(parts) == 2:
                    method, path = parts[0].upper(), parts[1]
                else:
                    method, path = "POST", parts[0] if parts else target
                sim = await self.handle_mutation_simulate(
                    action={"type": "http_request", "path": path, "method": method, "body": step.get("payload")}
                )
                elapsed = float(sim.execution_time_ms or 0.0)
                total += elapsed
                step_result = {
                    "target": target,
                    "statusCode": int(sim.status_code or 0),
                    "status": "passed" if sim.success else "failed",
                    "responseBody": sim.response,
                }
                results.append(self._fold_expect(step_result, step.get("expect"), sim.response))
            last = results[-1]
            verdict = {
                "status": "passed" if all(step["status"] == "passed" for step in results) else "failed",
                "target": kwargs.get("target") or last["target"],
                "statusCode": last["statusCode"],
                "steps": results,
                "diff": {"stepCount": len(results), "status": last["statusCode"], "responseBody": last.get("responseBody")},
                "timings": {
                    "t_action_ms": total,
                    "t_schema_ms": 0.0,
                    "t_propagation_ms": 0.0,
                    "t_dom_ms": 0.0,
                    "t_total_ms": total,
                },
                "durationMs": total,
                "scope": {
                    "dispatch": "in-process",
                    "checked": ["ordered multi-step ASGI dispatch against one app instance"],
                    "notExecuted": ["external processes", "real network", "persistent database state"],
                    "notSupported": ["browser/DOM assertions"],
                },
            }
            return self._fold_expect(
                verdict, kwargs.get("expect"), last.get("responseBody"), verdict["diff"], steps=results
            )
        if "assertions" in kwargs:
            res = await self.handle_verification_assert(assertions=kwargs.get("assertions", []))
            return res.model_dump()

        target = kwargs.get("target")
        payload = kwargs.get("payload")
        if target and ("/" in target or any(m in target for m in ["GET", "POST", "PUT", "DELETE", "PATCH"])):
            parts = target.strip().split(" ", 1)
            if len(parts) == 2:
                method, path = parts[0].upper(), parts[1]
            else:
                method, path = "POST", parts[0]
            _se_policy = kwargs.get("sideEffects")
            _se_sess = str(kwargs.get("sandboxSession") or "")
            _se_tp = str(kwargs.get("traceparent") or "")
            _se_captured = []
            if _se_policy or _se_sess or _se_tp:
                from tokensafe_python.core.side_effects import intercept_outbound_side_effects, SideEffectBlockedError
                with intercept_outbound_side_effects(_se_policy if isinstance(_se_policy, dict) else None, sandbox_session=_se_sess, traceparent=_se_tp) as _se_guard:
                    try:
                        sim = await self.handle_mutation_simulate(
                            action={"type": "http_request", "path": path, "method": method, "body": payload}
                        )
                    except SideEffectBlockedError as _se_err:
                        _se_captured = list(_se_guard.captured)
                        return {
                            "status": "failed",
                            "transportStatus": "failed",
                            "assertionStatus": "not_checked",
                            "faultOrigin": "sandbox",
                            "adapterWarnings": [str(_se_err)],
                            "sideEffectsCaptured": _se_captured,
                            **({"sandboxSession": _se_sess} if _se_sess else {}),
                            "target": target,
                            "diff": {},
                            "timings": {"t_action_ms": 0.0, "t_schema_ms": 0.0, "t_propagation_ms": 0.0, "t_dom_ms": 0.0, "t_total_ms": 0.0},
                            "durationMs": 0.0,
                            "scope": {"dispatch": "in-process", "checked": ["outbound side-effect guard"], "notExecuted": [], "notSupported": ["browser/DOM assertions"]},
                        }
                    _se_captured = list(_se_guard.captured)
            else:
                sim = await self.handle_mutation_simulate(
                    action={"type": "http_request", "path": path, "method": method, "body": payload}
                )
            elapsed = float(sim.execution_time_ms or 0.0)
            verdict = {
                "status": "passed" if sim.success else "failed",
                "target": target,
                "diff": sim.diff.model_dump() if sim.diff else {},
                "timings": {
                    "t_action_ms": elapsed,
                    "t_schema_ms": 0.0,
                    "t_propagation_ms": 0.0,
                    "t_dom_ms": 0.0,
                    "t_total_ms": elapsed,
                },
                "durationMs": elapsed,
                "scope": {
                    "dispatch": "in-process",
                    "checked": ["in-process ASGI dispatch against the live app"],
                    "notExecuted": ["external processes", "real network", "persistent database state"],
                    "notSupported": ["browser/DOM assertions"],
                },
                "statusCode": sim.status_code,
                "responseBody": sim.response,
                **({"sideEffectsCaptured": _se_captured} if _se_captured else {}),
                **({"sandboxSession": _se_sess} if _se_sess else {}),
                **({"rolledBack": True, "rollbackStatus": sim.rollback_status} if sim.rolled_back else {}),
            }
            return self._fold_expect(verdict, kwargs.get("expect"), sim.response, verdict["diff"])
        elif "action" in kwargs and isinstance(kwargs["action"], dict):
            sim = await self.handle_mutation_simulate(**kwargs)
            elapsed = float(sim.execution_time_ms or 0.0)
            verdict = {
                "status": "passed" if sim.success else "failed",
                "target": target,
                "diff": sim.diff.model_dump() if sim.diff else {},
                "timings": {
                    "t_action_ms": elapsed,
                    "t_schema_ms": 0.0,
                    "t_propagation_ms": 0.0,
                    "t_dom_ms": 0.0,
                    "t_total_ms": elapsed,
                },
                "durationMs": elapsed,
                "scope": {
                    "dispatch": "in-process",
                    "checked": ["in-process ASGI dispatch against the live app"],
                    "notExecuted": ["external processes", "real network", "persistent database state"],
                    "notSupported": ["browser/DOM assertions"],
                },
                "statusCode": sim.status_code,
                "responseBody": sim.response,
                **({"rolledBack": True, "rollbackStatus": sim.rollback_status} if sim.rolled_back else {}),
            }
            return self._fold_expect(verdict, kwargs.get("expect"), sim.response, verdict["diff"])
        # Nothing to check is not a pass (spec §4.4): ask for a target/action instead.
        raise OumvError(
            INVALID_PARAMS,
            "INVALID_PARAMS: verify requires a target, an action, or assertions",
        )

    async def handle_state_read(self, scope: Optional[str] = "all") -> StateReadResult:
        """Reads current runtime state, schemas, and routes."""
        return StateReadResult(
            runtime_type="backend/python",
            framework=self.framework,
            schema_models=self._schemas if scope in ("all", "models") else {},
            routes=self._routes if scope in ("all", "routes") else [],
            tracked_state=self.state.get_snapshot() if scope in ("all", "memory", "state") else {},
            timestamp=self.state.to_timestamp(),
        )

    async def handle_state_diff(self, before: Optional[dict] = None, after: Optional[dict] = None) -> StateDiffResult:
        """Computes structural diff between two state dictionaries."""
        return self.state.compute_diff(before, after)

    async def handle_causality_query(
        self,
        endpoint: Optional[str] = None,
        model: Optional[str] = None,
        node_type: Optional[str] = None,
        depth: int = 2,
    ) -> CausalityQueryResult:
        """Queries the causality graph."""
        return self.causality.query(endpoint=endpoint, model=model, node_type=node_type, depth=depth)

    async def handle_causality_trace(self, trigger_type: str = "http", identifier: str = "") -> List[Dict[str, str]]:
        """Returns step-by-step causal flow from trigger."""
        return self.causality.trace(trigger_type=trigger_type, identifier=identifier)

    async def handle_mutation_simulate(
        self,
        action: Optional[dict] = None,
        dry_run: bool = True,
        **kwargs
    ) -> MutationSimulateResult:
        """Simulates a mutation; a rollback is claimed only from the adopter's hook."""
        act_dict = action or kwargs
        act = MutationAction.model_validate(act_dict)

        start_time = time.perf_counter()
        before_state = self.state.get_snapshot()

        sim_response = None
        status_code = 200
        warnings = []
        db_queries = []

        self.db_sandbox.start_recording()

        async def dispatch_once():
            return await self._action_executor(
                path=act.path or "/",
                method=act.method or "GET",
                body=act.body,
                headers=act.headers or {},
                query_params=act.query_params or {},
                dry_run=True,
            )

        rollback_outcome = None
        try:
            if not self._action_executor:
                sim_response = {"mock": "Execution succeeded (no custom executor registered)"}
                status_code = 200
            elif self._sandbox_executor is not None:
                results, _total, rollback_outcome = await self._sandbox_executor([
                    {
                        "target": f"{act.method or 'GET'} {act.path or '/'}",
                        "method": act.method or "GET",
                        "path": act.path or "/",
                        "payload": act.body,
                        "headers": act.headers or {},
                    }
                ])
                sim_response = results[-1]["responseBody"]
                status_code = int(results[-1]["statusCode"])
            elif self.db_sandbox.has_run_hook():
                captured: Dict[str, Any] = {}

                async def run_once():
                    captured["body"], captured["status"] = await dispatch_once()
                    return captured

                rollback_outcome = await self.db_sandbox.run(run_once)
                sim_response = captured["body"]
                status_code = int(captured["status"])
            else:
                sim_response, status_code = await dispatch_once()
        except Exception as ex:
            warnings.append(f"Simulation failed: {str(ex)}")
            status_code = 500
            sim_response = {"error": str(ex)}
        finally:
            db_queries = self.db_sandbox.stop_recording()

        after_state = self.state.get_snapshot()
        diff = self.state.compute_diff(before_state, after_state)
        elapsed_ms = (time.perf_counter() - start_time) * 1000.0

        # §4.5: without the adopter's transaction hook this call cannot prove a
        # rollback, so it says `not_applicable` instead of inferring one from an
        # engine event. With the hook it reports exactly what the hook observed.
        if rollback_outcome is not None:
            rollback_verified = bool(rollback_outcome.rolled_back)
            rollback_status = "verified" if rollback_verified else "unverified"
            if not rollback_verified:
                warnings.append("Rollback unverified: the sandbox hook did not report a rollback.")
        else:
            rollback_verified = False
            rollback_status = "not_applicable"

        return MutationSimulateResult(
            success=status_code < 400,
            status_code=status_code,
            response=sim_response,
            diff=diff,
            db_queries=db_queries,
            warnings=warnings,
            rolled_back=rollback_verified,
            rollback_status=rollback_status,
            execution_time_ms=round(elapsed_ms, 2),
        )

    async def handle_mutation_apply(
        self,
        action: Optional[dict] = None,
        **kwargs
    ) -> MutationApplyResult:
        """Applies mutation live and commits state."""
        act_dict = action or kwargs
        act = MutationAction.model_validate(act_dict)

        start_time = time.perf_counter()
        self.db_sandbox.start_recording()

        sim_response = None
        status_code = 200
        try:
            if self._action_executor:
                sim_response, status_code = await self._action_executor(
                    path=act.path or "/",
                    method=act.method or "GET",
                    body=act.body,
                    headers=act.headers or {},
                    query_params=act.query_params or {},
                    dry_run=False,
                )
            else:
                sim_response = {"mock": "Applied"}
                status_code = 200
        except Exception as ex:
            status_code = 500
            sim_response = {"error": str(ex)}
        finally:
            db_queries = self.db_sandbox.stop_recording()

        elapsed_ms = (time.perf_counter() - start_time) * 1000.0
        return MutationApplyResult(
            success=status_code < 400,
            status_code=status_code,
            response=sim_response,
            mutation_id=str(uuid.uuid4()),
            db_queries=db_queries,
            applied_at=self.state.to_timestamp(),
            execution_time_ms=round(elapsed_ms, 2),
        )

    async def handle_verification_assert(
        self,
        assertions: List[dict],
        context: Optional[dict] = None
    ) -> VerificationAssertResult:
        """Evaluates assertion rules against simulation or mutation context."""
        ctx = context or {}
        results = []
        passed_count = 0
        failed_count = 0

        for raw_rule in assertions:
            rule = AssertionRule.model_validate(raw_rule)
            actual_val = self._extract_value(ctx, rule.target)

            ok, msg = self._evaluate_condition(actual_val, rule.operator, rule.expected)
            if ok:
                passed_count += 1
            else:
                failed_count += 1

            results.append({
                "target": rule.target,
                "operator": rule.operator,
                "expected": rule.expected,
                "actual": actual_val,
                "passed": ok,
                "message": msg,
            })

        return VerificationAssertResult(
            passed=(failed_count == 0),
            results=results,
            total_assertions=len(assertions),
            passed_count=passed_count,
            failed_count=failed_count,
        )

    def _extract_value(self, data: dict, path_str: str) -> Any:
        """Traverses dot-separated path in dict."""
        parts = path_str.split(".")
        current = data
        for p in parts:
            if isinstance(current, dict):
                current = current.get(p)
            elif hasattr(current, p):
                current = getattr(current, p)
            else:
                return None
        return current

    def _evaluate_condition(self, actual: Any, operator: str, expected: Any) -> (bool, str):
        op = operator.lower()
        if op == "eq":
            ok = (actual == expected)
            return ok, f"Expected {expected}, got {actual}" if not ok else "OK"
        elif op == "neq":
            ok = (actual != expected)
            return ok, f"Expected value not equal to {expected}, got {actual}" if not ok else "OK"
        elif op == "gt":
            ok = (actual is not None and actual > expected)
            return ok, f"Expected > {expected}, got {actual}" if not ok else "OK"
        elif op == "lt":
            ok = (actual is not None and actual < expected)
            return ok, f"Expected < {expected}, got {actual}" if not ok else "OK"
        elif op == "contains":
            ok = (expected in actual) if actual else False
            return ok, f"Expected {actual} to contain {expected}" if not ok else "OK"
        elif op == "exists":
            ok = (actual is not None)
            return ok, f"Expected target to exist" if not ok else "OK"
        return False, f"Unknown operator: {operator}"

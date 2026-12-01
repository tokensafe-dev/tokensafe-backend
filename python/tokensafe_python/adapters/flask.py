"""Flask adapter for TokenSafe OUMV (backend profile, WSGI).

Flask is WSGI-only: there is no ASGI scope to hand to the shared binding, so the
adapter wraps ``app.wsgi_app`` with the WSGI transport in ``_wsgi_binding`` and
claims the ``http`` transport only. Route discovery reads ``app.url_map``; the
verify executor runs the app's own test client, so a dispatched probe is a real
request through Flask's routing, middleware and error handling.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Iterable, Optional, Tuple

from tokensafe_python.adapters._http_binding import (
    register_declared_operations,
    write_discovery_descriptor,
)
from tokensafe_python.adapters._wsgi_binding import WSGIBinding, make_wsgi_action_executor
from tokensafe_python.core.runtime import OUMVRuntime


def discover_db_engine(app: Any) -> Optional[Any]:
    """Finds a SQLAlchemy engine the app already holds (Flask-SQLAlchemy layouts).

    Anything unrecognised stays ``None``: the runtime then advertises no query or
    sandbox capability instead of guessing at an engine that is not there.
    """
    candidates = []
    extensions = getattr(app, "extensions", None) or {}
    for name in ("sqlalchemy", "migrate"):
        extension = extensions.get(name)
        if extension is None:
            continue
        candidates.extend([getattr(extension, "engine", None), getattr(extension, "db", None)])
        db = getattr(extension, "db", None)
        candidates.extend([getattr(db, "engine", None), getattr(db, "session", None)])
    state = getattr(app, "config", None) or {}
    candidates.append(state.get("OUMV_DB_ENGINE"))
    for candidate in candidates:
        engine = getattr(candidate, "engine", candidate)
        if engine is not None and hasattr(engine, "connect"):
            return engine
    return None


class TokenSafeFlask:
    """Instruments a Flask application with OUMV runtime capabilities."""

    def __init__(
        self,
        app: Any,
        *,
        rpc_path: str = "/__oumv/rpc",
        db_engine: Optional[Any] = None,
        sandbox_run: Optional[Callable] = None,
        auto_discover: bool = True,
        host: str = "127.0.0.1",
        port: int = 5000,
        project_root: Optional[str] = None,
        permissions: Optional[Dict[str, Any]] = None,
        read_only: bool = False,
        allowed_origins: Optional[Iterable[str]] = None,
        allowed_hosts: Optional[Iterable[str]] = None,
    ):
        self.app = app
        self.rpc_path = rpc_path
        self.host = host
        self.port = port
        self.runtime = OUMVRuntime(
            framework="flask",
            db_engine=db_engine if db_engine is not None else discover_db_engine(app),
            project_root=project_root,
            permissions=permissions,
            read_only=read_only,
            # WSGI cannot express a server-push channel: claim HTTP only.
            transports=["http"],
        )
        self._binding = WSGIBinding(
            self.runtime,
            rpc_path=rpc_path,
            allowed_origins=allowed_origins,
            allowed_hosts=allowed_hosts,
        )
        self._introspect_app()
        register_declared_operations(self.runtime)
        executor = make_wsgi_action_executor(self._dispatch, sandbox_run)
        self.runtime.set_action_executor(executor)
        if sandbox_run is not None:
            # WSGI: the hook must own the worker thread's connection.
            self.runtime.set_sandbox_executor(executor.sandbox_execute)
        self._mount()
        if auto_discover:
            write_discovery_descriptor(self.runtime, host=host, port=port, rpc_path=rpc_path)

    # -- discovery -------------------------------------------------------

    def _introspect_app(self) -> None:
        """Registers every ``url_map`` rule that exposes a view function."""
        view_functions = getattr(self.app, "view_functions", {}) or {}
        for rule in (getattr(self.app, "url_map", None) or []).iter_rules():
            path = getattr(rule, "rule", None)
            if not path or path.startswith("/__oumv"):
                continue
            if getattr(rule, "endpoint", None) == "static":
                continue
            view = view_functions.get(rule.endpoint)
            handler_name = getattr(view, "__name__", None) or str(rule.endpoint)
            summary = (getattr(view, "__doc__", "") or "").strip()
            for method in sorted(getattr(rule, "methods", None) or {"GET"}):
                if method in ("HEAD", "OPTIONS"):
                    continue
                self.runtime.register_route(
                    path=path,
                    method=method,
                    handler_name=handler_name,
                    summary=summary,
                    metadata={"name": rule.endpoint},
                )

    # -- transport -------------------------------------------------------

    def _mount(self) -> None:
        """Intercepts the OUMV endpoints without touching Flask's own routes."""
        previous = self.app.wsgi_app

        def dispatcher(environ, start_response):
            if self._binding.owns(environ):
                return self._binding.handle(environ, start_response)
            return previous(environ, start_response)

        self.app.wsgi_app = dispatcher

    def _dispatch(
        self,
        path: str,
        method: str,
        body: Optional[Any],
        headers: Dict[str, str],
        query_params: Dict[str, Any],
        dry_run: bool,
    ) -> Tuple[Any, int]:
        """Runs one request through Flask's test client (verify dispatch)."""
        request_headers = dict(headers or {})
        if dry_run:
            request_headers["X-TokenSafe-Dry-Run"] = "true"
        client = self.app.test_client()
        kwargs: Dict[str, Any] = {"method": method.upper(), "headers": request_headers}
        if query_params:
            kwargs["query_string"] = query_params
        if body is not None:
            if isinstance(body, (dict, list)):
                kwargs["json"] = body
            else:
                kwargs["data"] = body if isinstance(body, (bytes, str)) else str(body)
        response = client.open(path, **kwargs)
        try:
            payload = response.get_json()
        except Exception:  # noqa: BLE001 - a non-JSON body is the app's answer
            payload = response.get_data(as_text=True)
        return payload, int(response.status_code)


def mount_tokensafe(app: Any, **kwargs: Any) -> TokenSafeFlask:
    """Mounts the OUMV runtime on a Flask app and returns the adapter."""
    return TokenSafeFlask(app, **kwargs)

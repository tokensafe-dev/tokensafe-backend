"""Django adapter for TokenSafe OUMV (backend profile, WSGI).

Django's default deployment is WSGI, so the adapter uses the shared WSGI binding
and claims the ``http`` transport only. Routes come from ``get_resolver()``:
Django does not declare allowed methods, so a function view is reported for GET
and POST (what its default dispatcher accepts) while a class-based view is
reported for its own ``http_method_names``. The verify executor runs
``django.test.Client``, so a dispatched probe goes through the real middleware
chain and URL resolution.
"""

from __future__ import annotations

import json
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from tokensafe_python.adapters._http_binding import (
    register_declared_operations,
    write_discovery_descriptor,
)
from tokensafe_python.adapters._wsgi_binding import WSGIBinding, make_wsgi_action_executor
from tokensafe_python.core.runtime import OUMVRuntime

_METHODS_ALWAYS = ("GET", "POST")


def _pattern_to_path(pattern: Any) -> str:
    """Converts a Django URL pattern into the OUMV route path (leading slash)."""
    route = getattr(pattern, "_route", None)
    if isinstance(route, str) and route:
        path = "/" + route.lstrip("/")
        return path or "/"
    raw = str(getattr(pattern, "pattern", pattern) or "")
    # A regex pattern is reported verbatim, with its anchors dropped.
    return "/" + raw.strip("^$").lstrip("/")


def _methods_for(callback: Any) -> List[str]:
    """Django does not declare methods for a function view; a CBV does."""
    view_class = getattr(callback, "view_class", None)
    declared = getattr(view_class, "http_method_names", None)
    if declared:
        return [method.upper() for method in declared if method.upper() not in ("HEAD", "OPTIONS")]
    return list(_METHODS_ALWAYS)


def _walk_urls(patterns: Any, prefix: str = "") -> List[Tuple[str, Any]]:
    """Flattens the URL resolver tree into (path, callback) pairs."""
    from django.urls import URLPattern, URLResolver  # imported lazily: Django optional

    found: List[Tuple[str, Any]] = []
    for entry in patterns or []:
        if isinstance(entry, URLResolver):
            nested_prefix = prefix + _pattern_to_path(entry.pattern)
            found.extend(_walk_urls(entry.url_patterns, nested_prefix))
            continue
        if isinstance(entry, URLPattern):
            path = prefix + _pattern_to_path(entry.pattern)
            found.append((path.rstrip("/") or "/", entry.callback))
    return found


class TokenSafeDjango:
    """Instruments a Django WSGI application with OUMV runtime capabilities."""

    def __init__(
        self,
        application: Any,
        *,
        rpc_path: str = "/__oumv/rpc",
        db_engine: Optional[Any] = None,
        sandbox_run: Optional[Callable] = None,
        auto_discover: bool = True,
        host: str = "127.0.0.1",
        port: int = 8000,
        project_root: Optional[str] = None,
        permissions: Optional[Dict[str, Any]] = None,
        read_only: bool = False,
        allowed_origins: Optional[Iterable[str]] = None,
        allowed_hosts: Optional[Iterable[str]] = None,
    ):
        self.application = application
        self.rpc_path = rpc_path
        self.host = host
        self.port = port
        self.runtime = OUMVRuntime(
            framework="django",
            db_engine=db_engine,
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
        self._introspect_urls()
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

    def _introspect_urls(self) -> None:
        from django.urls import get_resolver  # noqa: PLC0415 - Django optional

        for path, callback in _walk_urls(get_resolver().url_patterns):
            if path.startswith("/__oumv") or path in ("/favicon.ico",):
                continue
            handler_name = getattr(callback, "__name__", None) or type(callback).__name__
            summary = (getattr(callback, "__doc__", "") or "").strip()
            for method in _methods_for(callback):
                self.runtime.register_route(
                    path=path,
                    method=method,
                    handler_name=handler_name,
                    summary=summary,
                    metadata={"name": handler_name},
                )

    # -- transport -------------------------------------------------------

    def _mount(self) -> None:
        previous = self.application

        def dispatcher(environ, start_response):
            if self._binding.owns(environ):
                return self._binding.handle(environ, start_response)
            return previous(environ, start_response)

        self.application = dispatcher

    def _dispatch(
        self,
        path: str,
        method: str,
        body: Optional[Any],
        headers: Dict[str, str],
        query_params: Dict[str, Any],
        dry_run: bool,
    ) -> Tuple[Any, int]:
        from django.test import Client  # noqa: PLC0415 - Django optional

        request_headers = dict(headers or {})
        if dry_run:
            request_headers["X-TokenSafe-Dry-Run"] = "true"
        data = None
        content_type = "application/json"
        if body is not None:
            if isinstance(body, (dict, list)):
                data = json.dumps(body)
            elif isinstance(body, bytes):
                data = body
            else:
                data = str(body)
        query_string = ""
        if query_params:
            from urllib.parse import urlencode

            query_string = urlencode({key: value for key, value in query_params.items()})
        # Django's test client defaults to SERVER_NAME="testserver"; a real app's
        # ALLOWED_HOSTS refuses that, so verify answered 400 on every deployment.
        # Dispatch as the host the adapter was configured for.
        client = Client(SERVER_NAME=self.host, SERVER_PORT=str(self.port))
        response = client.generic(
            method.upper(),
            path + (f"?{query_string}" if query_string else ""),
            data=data or "",
            content_type=content_type,
            headers=request_headers,
        )
        payload: Any
        try:
            payload = json.loads(response.content.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            payload = response.content.decode("utf-8", errors="replace")
        return payload, int(response.status_code)


def mount_tokensafe(application: Any, **kwargs: Any) -> TokenSafeDjango:
    """Mounts the OUMV runtime on a Django WSGI application."""
    return TokenSafeDjango(application, **kwargs)

"""ContextVar-scoped outbound HTTP/broker side-effect guard for OUMV sandbox verify."""

from __future__ import annotations

import contextlib
import contextvars
import json
import threading
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, Iterator, List, Optional


class SideEffectBlockedError(RuntimeError):
    """Raised when an outbound HTTP or broker call is blocked in fail_closed mode."""


@dataclass
class SideEffectGuard:
    mode: str = "fail_closed"
    allow_hosts: tuple[str, ...] = ()
    sandbox_session: str = ""
    traceparent: str = ""
    captured: List[Dict[str, Any]] = field(default_factory=list)
    blocked: bool = False

    def is_host_allowed(self, url: str) -> bool:
        parsed = urllib.parse.urlparse(str(url or ""))
        host = (parsed.hostname or "").lower()
        netloc = (parsed.netloc or "").lower()
        if host in ("127.0.0.1", "localhost", "::1"):
            return True
        for raw in self.allow_hosts:
            al = raw.strip().lower()
            if al and (host == al or netloc == al):
                return True
        return False

    def target_of(self, url: str) -> str:
        parsed = urllib.parse.urlparse(str(url or ""))
        return f"{parsed.netloc}{parsed.path}" or str(url)

    def record(self, kind: str, target: str, action: str, *, method: str = "", topic: str = "", summary: str = "") -> None:
        item: Dict[str, Any] = {"kind": kind, "target": target, "action": action}
        if method:
            item["method"] = method
        if topic:
            item["topic"] = topic
        if summary:
            item["summary"] = summary
        if action == "blocked":
            self.blocked = True
        self.captured.append(item)


_ACTIVE_GUARD: contextvars.ContextVar[Optional[SideEffectGuard]] = contextvars.ContextVar(
    "oumv_side_effect_guard", default=None
)
_PATCH_LOCK = threading.Lock()
_PATCH_COUNT = 0
_ORIG_URLLIB_OPEN = None
_ORIG_HTTPX_SEND = None
_ORIG_HTTPX_ASYNC_SEND = None


def active_guard() -> Optional[SideEffectGuard]:
    return _ACTIVE_GUARD.get()


def _install_patches() -> None:
    global _PATCH_COUNT, _ORIG_URLLIB_OPEN, _ORIG_HTTPX_SEND, _ORIG_HTTPX_ASYNC_SEND
    with _PATCH_LOCK:
        _PATCH_COUNT += 1
        if _PATCH_COUNT > 1:
            return
        _ORIG_URLLIB_OPEN = urllib.request.OpenerDirector.open

        def _guarded_urllib_open(self, fullurl, data=None, timeout=None):  # type: ignore[no-untyped-def]
            guard = _ACTIVE_GUARD.get()
            if guard is None:
                return _ORIG_URLLIB_OPEN(self, fullurl, data=data, timeout=timeout)
            url = fullurl.full_url if hasattr(fullurl, "full_url") else str(fullurl)
            method = fullurl.get_method() if hasattr(fullurl, "get_method") else ("POST" if data is not None else "GET")
            target = guard.target_of(url)
            if guard.is_host_allowed(url):
                if hasattr(fullurl, "add_header"):
                    if guard.sandbox_session:
                        fullurl.add_header("X-OUMV-Sandbox-Session", guard.sandbox_session)
                    if guard.traceparent:
                        fullurl.add_header("traceparent", guard.traceparent)
                guard.record("http", target, "allowed", method=method)
                return _ORIG_URLLIB_OPEN(self, fullurl, data=data, timeout=timeout)
            if guard.mode == "allow":
                guard.record("http", target, "allowed", method=method)
                return _ORIG_URLLIB_OPEN(self, fullurl, data=data, timeout=timeout)
            if guard.mode == "record_stub":
                guard.record("http", target, "stubbed", method=method, summary="outbound HTTP stubbed by sandbox")
                import io
                return io.BytesIO(b'{"oumv_stub":true}')
            guard.record("http", target, "blocked", method=method, summary="outbound HTTP blocked by fail_closed sandbox")
            raise SideEffectBlockedError(f"OUMV_SIDE_EFFECT_BLOCKED: {method} {target}")

        urllib.request.OpenerDirector.open = _guarded_urllib_open  # type: ignore[method-assign]

        try:
            import httpx

            _ORIG_HTTPX_SEND = httpx.Client.send
            _ORIG_HTTPX_ASYNC_SEND = httpx.AsyncClient.send

            def _handle_httpx(request: Any, guard: SideEffectGuard) -> Optional[Any]:
                url = str(request.url)
                method = str(request.method)
                target = guard.target_of(url)
                if guard.is_host_allowed(url):
                    if guard.sandbox_session:
                        request.headers["X-OUMV-Sandbox-Session"] = guard.sandbox_session
                    if guard.traceparent:
                        request.headers["traceparent"] = guard.traceparent
                    guard.record("http", target, "allowed", method=method)
                    return None
                if guard.mode == "allow":
                    guard.record("http", target, "allowed", method=method)
                    return None
                if guard.mode == "record_stub":
                    guard.record("http", target, "stubbed", method=method, summary="outbound HTTP stubbed by sandbox")
                    return httpx.Response(200, json={"oumv_stub": True}, headers={"X-OUMV-Stub": "1"}, request=request)
                guard.record("http", target, "blocked", method=method, summary="outbound HTTP blocked by fail_closed sandbox")
                raise SideEffectBlockedError(f"OUMV_SIDE_EFFECT_BLOCKED: {method} {target}")

            def _guarded_send(self, request, *args, **kwargs):  # type: ignore[no-untyped-def]
                guard = _ACTIVE_GUARD.get()
                if guard is not None:
                    stub = _handle_httpx(request, guard)
                    if stub is not None:
                        return stub
                return _ORIG_HTTPX_SEND(self, request, *args, **kwargs)

            async def _guarded_async_send(self, request, *args, **kwargs):  # type: ignore[no-untyped-def]
                guard = _ACTIVE_GUARD.get()
                if guard is not None:
                    stub = _handle_httpx(request, guard)
                    if stub is not None:
                        return stub
                return await _ORIG_HTTPX_ASYNC_SEND(self, request, *args, **kwargs)

            httpx.Client.send = _guarded_send  # type: ignore[method-assign]
            httpx.AsyncClient.send = _guarded_async_send  # type: ignore[method-assign]
        except Exception:
            pass


def _uninstall_patches() -> None:
    global _PATCH_COUNT
    with _PATCH_LOCK:
        if _PATCH_COUNT <= 0:
            return
        _PATCH_COUNT -= 1
        if _PATCH_COUNT > 0:
            return
        if _ORIG_URLLIB_OPEN is not None:
            urllib.request.OpenerDirector.open = _ORIG_URLLIB_OPEN  # type: ignore[method-assign]
        try:
            import httpx
            if _ORIG_HTTPX_SEND is not None:
                httpx.Client.send = _ORIG_HTTPX_SEND  # type: ignore[method-assign]
            if _ORIG_HTTPX_ASYNC_SEND is not None:
                httpx.AsyncClient.send = _ORIG_HTTPX_ASYNC_SEND  # type: ignore[method-assign]
        except Exception:
            pass


@contextlib.contextmanager
def intercept_outbound_side_effects(
    policy: Optional[Dict[str, Any]] = None,
    *,
    sandbox_session: str = "",
    traceparent: str = "",
) -> Iterator[SideEffectGuard]:
    mode = "fail_closed"
    allow_hosts: tuple[str, ...] = ()
    if isinstance(policy, dict):
        m = str(policy.get("mode") or "").strip().lower()
        if m in ("fail_closed", "record_stub", "allow"):
            mode = m
        raw_allow = policy.get("allowHosts")
        if isinstance(raw_allow, list):
            allow_hosts = tuple(str(h).strip() for h in raw_allow if str(h).strip())
    guard = SideEffectGuard(
        mode=mode,
        allow_hosts=allow_hosts,
        sandbox_session=str(sandbox_session or "").strip(),
        traceparent=str(traceparent or "").strip(),
    )
    _install_patches()
    token = _ACTIVE_GUARD.set(guard)
    try:
        yield guard
    finally:
        _ACTIVE_GUARD.reset(token)
        _uninstall_patches()


def guard_broker_publish(broker: str, topic: str) -> None:
    guard = _ACTIVE_GUARD.get()
    if guard is None:
        return
    target = f"{broker}://{topic}"
    if guard.mode == "allow":
        guard.record("broker", target, "allowed", topic=topic)
        return
    if guard.mode == "record_stub":
        guard.record("broker", target, "stubbed", topic=topic, summary="broker publish suppressed by sandbox")
        return
    guard.record("broker", target, "blocked", topic=topic, summary="broker publish blocked by fail_closed sandbox")
    raise SideEffectBlockedError(f"OUMV_SIDE_EFFECT_BLOCKED: broker {target}")

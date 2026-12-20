"""Origin / Host gate shared by every OUMV binding (ASGI, WSGI, SSE, WebSocket).

The runtime exposes source read and write. Without this gate any web page the
developer visits could reach it on localhost: a permissive CORS preflight lets a
cross-site ``fetch`` through, a WebSocket has no CORS at all, and DNS rebinding
turns a foreign origin into a "same-origin" one. The contract (shared with the
Node, Go, Java, PHP and .NET runtimes):

1. ``Origin`` present → accepted only when its host is loopback (``localhost``,
   ``*.localhost``, ``127.0.0.0/8``, ``[::1]``; http/https, any port) or it
   exactly matches the origin allowlist. The literal ``null`` is rejected.
   Requests without ``Origin`` (agents, curl, the gateway) are unaffected.
2. No auth token configured → the ``Host`` hostname must be loopback or in the
   host allowlist (DNS rebinding). A configured token skips this check.
3. CORS is never ``*``: an accepted origin is reflected with ``Vary: Origin``;
   a rejected request gets HTTP 403 (WebSocket: close 1008) and no CORS headers.

Allowlists come from ``OUMV_ALLOWED_ORIGINS`` / ``OUMV_ALLOWED_HOSTS``
(comma-separated) plus the adapters' ``allowed_origins`` / ``allowed_hosts``
keyword options. The environment is read per request, like the auth token.
"""

from __future__ import annotations

import ipaddress
import os
from typing import Dict, Iterable, Optional, Tuple
from urllib.parse import urlsplit

ORIGINS_ENV = "OUMV_ALLOWED_ORIGINS"
HOSTS_ENV = "OUMV_ALLOWED_HOSTS"
AUTH_TOKEN_ENV = "TOKENSAFE_OUMV_AUTH_TOKEN"

ALLOW_METHODS = "POST, OPTIONS, GET"
ALLOW_HEADERS = "Content-Type, Authorization, X-OUMV-Auth-Token, X-OUMV-Session-Token, Last-Event-ID"

ORIGIN_REASON = "origin_not_allowed"
HOST_REASON = "host_not_allowed"

# Spec §2.2 (revision v1.21): the refusal is HTTP 403 with the §5.1 envelope and
# data.reason naming which check failed.
REFUSAL_BODY = {
    "jsonrpc": "2.0",
    "id": None,
    "error": {
        "code": -32007,
        "message": "PERMISSION_DENIED: request Origin or Host is not allowed",
        "data": {"reason": ORIGIN_REASON},
    },
}


def refusal_body(reason: Optional[str]) -> Dict[str, object]:
    """The §2.2 403 envelope for a refused cross-site request."""
    body = {
        "jsonrpc": "2.0",
        "id": None,
        "error": {
            "code": -32007,
            "message": "PERMISSION_DENIED: request Origin or Host is not allowed",
            "data": {"reason": reason or ORIGIN_REASON},
        },
    }
    return body


def _split(values: Optional[Iterable[str]]) -> Tuple[str, ...]:
    if values is None:
        return ()
    if isinstance(values, str):
        values = values.split(",")
    return tuple(item.strip() for item in values if item and item.strip())


def _normalize_origin(origin: str) -> str:
    return origin.strip().rstrip("/").lower()


def is_loopback_hostname(hostname: Optional[str]) -> bool:
    """``localhost``, ``*.localhost``, ``127.0.0.0/8`` or ``::1``."""
    if not hostname:
        return False
    name = hostname.strip().lower().rstrip(".")
    if name.startswith("[") and name.endswith("]"):
        name = name[1:-1]
    if name == "localhost" or name.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address.is_loopback


def _hostname_of_host_header(host: str) -> Optional[str]:
    try:
        return urlsplit("//" + host.strip()).hostname
    except ValueError:
        return None


def auth_token_configured() -> bool:
    return bool(os.environ.get(AUTH_TOKEN_ENV, "").strip())


class OriginPolicy:
    """Decides whether a request may reach an OUMV endpoint, and its CORS headers."""

    def __init__(
        self,
        allowed_origins: Optional[Iterable[str]] = None,
        allowed_hosts: Optional[Iterable[str]] = None,
    ):
        self._origins = _split(allowed_origins)
        self._hosts = _split(allowed_hosts)

    def allowed_origins(self) -> Tuple[str, ...]:
        return self._origins + _split(os.environ.get(ORIGINS_ENV, ""))

    def allowed_hosts(self) -> Tuple[str, ...]:
        return self._hosts + _split(os.environ.get(HOSTS_ENV, ""))

    def origin_allowed(self, origin: str) -> bool:
        value = origin.strip()
        if not value or value.lower() == "null" or value == "*":
            return False
        normalized = _normalize_origin(value)
        if any(entry.strip() != "*" and _normalize_origin(entry) == normalized for entry in self.allowed_origins()):
            return True
        try:
            parts = urlsplit(value)
            hostname = parts.hostname
        except ValueError:
            return False
        if parts.scheme.lower() not in ("http", "https"):
            return False
        if parts.username is not None or parts.password is not None:
            return False
        if parts.path not in ("", "/") or parts.query or parts.fragment:
            return False
        return is_loopback_hostname(hostname)

    def host_allowed(self, host: Optional[str]) -> bool:
        # HTTP/1.1 requires Host. A browser always sends one, so a request without
        # it is not a browser request — refusing it closes the "omit the header to
        # skip the rebinding check" hole rather than treating it as trusted.
        if host is None or not host.strip():
            return False
        hostname = _hostname_of_host_header(host)
        if hostname is None:
            return False
        if is_loopback_hostname(hostname):
            return True
        raw = host.strip().lower()
        for entry in self.allowed_hosts():
            candidate = entry.lower()
            if candidate == hostname or candidate == raw:
                return True
        return False

    def _origin_explicitly_listed(self, origin: Optional[str]) -> bool:
        if not origin:
            return False
        normalized = _normalize_origin(origin)
        if not normalized or normalized == "null" or normalized == "*":
            return False
        return any(entry.strip() != "*" and _normalize_origin(entry) == normalized for entry in self.allowed_origins())

    def refusal_reason(
        self,
        origin: Optional[str],
        host: Optional[str],
        sec_fetch_site: Optional[str] = None,
    ) -> Optional[str]:
        """None when the request may proceed, else the §2.2 `data.reason` token."""
        if not auth_token_configured() and not self.host_allowed(host):
            return HOST_REASON
        fetch_site = (sec_fetch_site or "").strip().lower()
        if origin is not None:
            if not origin.strip() or not self.origin_allowed(origin):
                return ORIGIN_REASON
            if fetch_site == "cross-site" and not self._origin_explicitly_listed(origin):
                return ORIGIN_REASON
        elif fetch_site == "cross-site" and not auth_token_configured():
            return ORIGIN_REASON
        return None

    def check(
        self,
        origin: Optional[str],
        host: Optional[str],
        sec_fetch_site: Optional[str] = None,
    ) -> bool:
        """True when the request may proceed (rules 1 and 2)."""
        return self.refusal_reason(origin, host, sec_fetch_site=sec_fetch_site) is None

    @staticmethod
    def cors_headers(origin: Optional[str], *, preflight: bool = False) -> Dict[str, str]:
        """CORS for an accepted request: reflect the origin, never ``*``."""
        if not origin:
            if preflight:
                return {"Access-Control-Allow-Methods": ALLOW_METHODS,
                        "Access-Control-Allow-Headers": ALLOW_HEADERS}
            return {}
        headers = {"Access-Control-Allow-Origin": origin, "Vary": "Origin"}
        if preflight:
            headers["Access-Control-Allow-Methods"] = ALLOW_METHODS
            headers["Access-Control-Allow-Headers"] = ALLOW_HEADERS
        return headers

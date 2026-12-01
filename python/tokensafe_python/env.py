"""Deployment gate shared by every Python adapter (P0-2/P0-5).

OUMV exposes a mutation surface, so a production deployment must never get it by
accident: outside a development tier the runtime is served only when an auth
token is configured (the token then guards every call). A tokenless deployment
also refuses a non-loopback client even in development.
"""

from __future__ import annotations

import ipaddress
import json
import os
from pathlib import Path
from typing import Iterable, List, Mapping, Optional, Sequence

PRODUCTION_NAMES = frozenset({"production", "prod", "staging", "stage"})
DEVELOPMENT_NAMES = frozenset({"development", "dev", "test", "local", "localhost"})
# Commands the conformance suite and an honest "build failed" answer rely on.
# Everything else a client asks to run must be configured (spec §14.3).
DEFAULT_BUILD_ALLOWLIST = ("true", "false")


def _env(env: Optional[Mapping[str, str]] = None) -> Mapping[str, str]:
    return os.environ if env is None else env


def is_production_deployment(env: Optional[Mapping[str, str]] = None) -> bool:
    values = _env(env)
    for name in ("APP_ENV", "ENVIRONMENT", "FLASK_ENV", "DJANGO_ENV", "ENV"):
        value = str(values.get(name) or "").strip().lower()
        if value and value in PRODUCTION_NAMES:
            return True
    return False


def is_development_deployment(env: Optional[Mapping[str, str]] = None) -> bool:
    """Development is opt-in: an unset tier is production, like Go.

    The launcher marker (``TOKENSAFE_OUMV_AUTOMOUNT=1``, written by
    ``tokensafe run-backend``) names a tier only when no tier variable is set;
    an explicit ``APP_ENV=production`` always wins.
    """
    values = _env(env)
    tier_set = False
    for name in ("APP_ENV", "ENVIRONMENT", "FLASK_ENV", "DJANGO_ENV", "ENV"):
        value = str(values.get(name) or "").strip().lower()
        if not value:
            continue
        tier_set = True
        if value in DEVELOPMENT_NAMES:
            return True
    if tier_set:
        return False
    marker = str(values.get("TOKENSAFE_OUMV_AUTOMOUNT") or "").strip().lower()
    return marker in ("1", "true", "yes", "on")


def oumv_deployment_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """Enabled = not explicitly disabled and (development tier or a token)."""
    values = _env(env)
    if str(values.get("TOKENSAFE_OUMV_ENABLED") or "").strip().lower() in ("0", "false", "no", "off"):
        return False
    token = str(values.get("TOKENSAFE_OUMV_AUTH_TOKEN") or "").strip()
    if token:
        return True
    return is_development_deployment(values)


def is_loopback_host(host: Optional[str]) -> bool:
    """True for a loopback IP or hostname; a missing peer is an in-process call.

    A real ASGI/WSGI server always reports the peer as an IP (or a hostname such
    as ``localhost``); a missing value (an in-process WSGI call) or a non-IP value
    (Starlette's ``testclient``, a unix socket) cannot be a remote network peer,
    so it is treated as local.
    """
    candidate = str(host or "").strip().strip("[]")
    if not candidate:
        return True
    if candidate == "localhost":
        return True
    try:
        return ipaddress.ip_address(candidate).is_loopback
    except ValueError:
        return True


def build_allowlist(
    workspace_dir: str,
    configured: Sequence[str] = (),
    env: Optional[Mapping[str, str]] = None,
) -> List[str]:
    """§14.3 allowlist: option, env, and <workspace>/.tokensafe/oumv.json build.allowlist."""
    values = _env(env)
    entries: List[str] = list(DEFAULT_BUILD_ALLOWLIST) + [str(item) for item in configured]
    entries.extend(str(values.get("TOKENSAFE_OUMV_BUILD_ALLOWLIST") or "").split(","))
    try:
        raw = (Path(workspace_dir) / ".tokensafe" / "oumv.json").read_text(encoding="utf-8")
        policy = json.loads(raw)
        allowlist = policy.get("build", {}).get("allowlist") if isinstance(policy, dict) else None
        if isinstance(allowlist, list):
            entries.extend(str(item) for item in allowlist)
    except (OSError, ValueError):
        pass
    seen = set()
    out: List[str] = []
    for item in entries:
        command = item.strip()
        if command and command not in seen:
            seen.add(command)
            out.append(command)
    return out


def build_command_allowed(
    command: str,
    workspace_dir: str,
    configured: Sequence[str] = (),
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    return str(command or "").strip() in build_allowlist(workspace_dir, configured, env)

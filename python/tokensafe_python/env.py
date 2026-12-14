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
import shlex
from pathlib import Path
from typing import Iterable, List, Mapping, Optional, Sequence

PRODUCTION_NAMES = frozenset({"production", "prod", "staging", "stage"})
# Explicit opt-in for in-process transports (httpx ASGITransport, Django's test
# client, a unix socket): those have no TCP peer, so they are not loopback unless
# the host says so. Never set this in a real deployment.
IN_PROCESS_ENV = "TOKENSAFE_OUMV_IN_PROCESS"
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


def in_process_peer_allowed(env: Optional[Mapping[str, str]] = None) -> bool:
    """Explicit host opt-in for in-process transports with no TCP peer.

    A test client or a unix-socket call reports no routable peer; a deployment
    that legitimately serves one (and cannot set a token) must set
    ``TOKENSAFE_OUMV_IN_PROCESS=1`` rather than relying on the gate guessing.
    """
    values = _env(env)
    return str(values.get(IN_PROCESS_ENV) or "").strip().lower() in ("1", "true", "yes", "on")


def is_loopback_host(host: Optional[str], *, allow_in_process: bool = False) -> bool:
    """True only for a loopback IP or hostname (fail-closed).

    A missing peer (empty string) or a non-IP value (Starlette's ``testclient``,
    a unix socket) is *not* loopback: an in-process transport must opt in through
    ``allow_in_process`` (``TOKENSAFE_OUMV_IN_PROCESS=1``), so a misconfigured
    real server cannot be mistaken for a local caller.
    """
    candidate = str(host or "").strip().strip("[]")
    if not candidate:
        return allow_in_process
    if candidate == "localhost":
        return True
    try:
        return ipaddress.ip_address(candidate).is_loopback
    except ValueError:
        return allow_in_process


def repo_build_policy_allowed(env: Optional[Mapping[str, str]] = None) -> bool:
    values = _env(env)
    raw = str(values.get("TOKENSAFE_OUMV_ALLOW_REPO_BUILD") or "").strip().lower()
    return raw in ("1", "true", "yes")


def _user_policy_path(env: Optional[Mapping[str, str]] = None) -> Optional[Path]:
    values = _env(env)
    home = str(values.get("TOKENSAFE_HOME") or "").strip()
    if home:
        return Path(home) / "oumv.json"
    return Path.home() / ".tokensafe" / "oumv.json"


def _read_policy_allowlist(path: Optional[Path]) -> List[str]:
    if path is None:
        return []
    try:
        raw = path.read_text(encoding="utf-8")
        policy = json.loads(raw)
        allowlist = policy.get("build", {}).get("allowlist") if isinstance(policy, dict) else None
        if isinstance(allowlist, list):
            return [str(item) for item in allowlist]
    except (OSError, ValueError):
        pass
    return []


def build_allowlist(
    workspace_dir: str,
    configured: Sequence[str] = (),
    env: Optional[Mapping[str, str]] = None,
) -> List[str]:
    """§14.3 allowlist: option, env, user policy, and opted-in .tokensafe/oumv.json."""
    values = _env(env)
    entries: List[str] = list(DEFAULT_BUILD_ALLOWLIST) + [str(item) for item in configured]
    entries.extend(str(values.get("TOKENSAFE_OUMV_BUILD_ALLOWLIST") or "").split(","))
    entries.extend(_read_policy_allowlist(_user_policy_path(env)))
    if repo_build_policy_allowed(env):
        entries.extend(_read_policy_allowlist(Path(workspace_dir) / ".tokensafe" / "oumv.json"))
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


def _read_declared_policy_build(path: Optional[Path]) -> Optional[str]:
    if path is None:
        return None
    try:
        raw = path.read_text(encoding="utf-8")
        policy = json.loads(raw)
    except (OSError, ValueError):
        return None
    if isinstance(policy, dict):
        commands = policy.get("commands")
        declared = commands.get("build") if isinstance(commands, dict) else None
        if declared is None:
            build = policy.get("build")
            declared = build.get("command") if isinstance(build, dict) else None
        if isinstance(declared, list):
            parts = [str(item).strip() for item in declared if str(item).strip()]
            if parts:
                return " ".join(shlex.quote(part) for part in parts)
        if isinstance(declared, str) and declared.strip():
            return declared.strip()
    return None


def project_build_command(
    workspace_dir: str,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    """The command THIS project declared, or None — never a tool we prefer.

    User-owned `~/.tokensafe/oumv.json` (or opted-in in-repo `.tokensafe/oumv.json`)
    `commands.build` wins; otherwise a ``Makefile`` ``build`` target is the
    project's own entry point. Python has no standard build-script declaration.
    """
    user_cmd = _read_declared_policy_build(_user_policy_path(env))
    if user_cmd:
        return user_cmd
    if repo_build_policy_allowed(env):
        repo_cmd = _read_declared_policy_build(Path(workspace_dir) / ".tokensafe" / "oumv.json")
        if repo_cmd:
            return repo_cmd
    makefile = Path(workspace_dir) / "Makefile"
    try:
        text = makefile.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith(("\t", "#")) or ":" not in line:
            continue
        name = line.split(":", 1)[0].strip()
        if name == "build" and "=" not in name:
            return "make build"
    return None

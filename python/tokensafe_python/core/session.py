"""Handshake sessions (spec §3).

A session is advisory: callers may omit `sessionId` (stateless mode), but a supplied
id must be live. Expiry is enforced on read, so no background sweeper is needed.
"""

from __future__ import annotations

from contextlib import contextmanager
import errno
import hashlib
import json
import os
import secrets
import time
from typing import Dict, Optional

DEFAULT_TTL_SECONDS = 3600
MAX_TTL_SECONDS = 86400

# §3.2 (wire 1.8.0): per-session request budget.
DEFAULT_RATE_LIMIT = 600
DEFAULT_RATE_WINDOW_SECONDS = 60
MAX_RATE_LIMIT_REQUESTS = 10000


def clamp_ttl(seconds: int) -> int:
    """Clamps a client-requested lifetime to [1, 86400] (spec §3, wire 1.5.0)."""
    return max(1, min(int(seconds), MAX_TTL_SECONDS))


def clamp_rate_limit(requested: Optional[int]) -> int:
    """A requested budget only ever tightens the default (spec §3.2, wire 1.8.0)."""
    try:
        value = int(requested) if requested is not None else DEFAULT_RATE_LIMIT
    except (TypeError, ValueError):
        value = DEFAULT_RATE_LIMIT
    return max(1, min(value, DEFAULT_RATE_LIMIT, MAX_RATE_LIMIT_REQUESTS))


class SessionRegistry:
    def __init__(self, ttl_seconds: int = DEFAULT_TTL_SECONDS):
        self.ttl = max(int(ttl_seconds), 1)
        self._sessions: Dict[str, float] = {}
        # sessionId -> [limit, window_start, used]
        self._budgets: Dict[str, list] = {}
        # §3 (wire 1.11.0): sessionId -> sha256 of the auth token presented at handshake.
        self._bindings: Dict[str, str] = {}

    def _prune_expired(self, now: float) -> None:
        expired = [sid for sid, exp in self._sessions.items() if now > exp]
        for sid in expired:
            self._sessions.pop(sid, None)
            self._budgets.pop(sid, None)
            self._bindings.pop(sid, None)

    def create(self, ttl_seconds: Optional[int] = None, rate_limit_requests: Optional[int] = None, binding: str = "") -> str:
        """Issues a session; a requested lifetime and budget are clamped, not trusted."""
        now = time.time()
        self._prune_expired(now)
        ttl = self.ttl if ttl_seconds is None else clamp_ttl(ttl_seconds)
        session_id = "sess-" + secrets.token_hex(8)
        self._sessions[session_id] = now + ttl
        self._budgets[session_id] = [clamp_rate_limit(rate_limit_requests), now, 0]
        self._bindings[session_id] = binding
        return session_id

    def granted_ttl(self, requested: Optional[int]) -> int:
        """The lifetime the runtime answers for a request (spec §3, wire 1.5.0)."""
        return self.ttl if requested is None else clamp_ttl(requested)

    def consume(self, session_id: Optional[str], binding: str = "") -> Optional[int]:
        """Charges one request to the session budget (§3.2).

        Returns the retry hint in milliseconds when the window is exhausted, ``None``
        when the call may proceed. Unknown, absent or differently-bound ids have no
        budget to track.
        """
        if not session_id:
            return None
        now = time.time()
        self._prune_expired(now)
        if self._bindings.get(session_id, "") != binding:
            return None
        budget = self._budgets.get(session_id)
        if budget is None:
            return None
        expires_at = self._sessions.get(session_id)
        if expires_at is not None and now > expires_at:
            return None
        limit, window_start, used = budget
        if now - window_start >= DEFAULT_RATE_WINDOW_SECONDS:
            window_start, used = now, 0
        if used >= limit:
            self._budgets[session_id] = [limit, window_start, used]
            return max(int((window_start + DEFAULT_RATE_WINDOW_SECONDS - now) * 1000), 1)
        self._budgets[session_id] = [limit, window_start, used + 1]
        return None

    def validate(self, session_id: Optional[str], binding: str = "") -> bool:
        if not session_id:
            return True  # stateless callers are allowed only without a metered runtime
        expires_at = self._sessions.get(session_id)
        if expires_at is None:
            return False
        if time.time() > expires_at:
            self._sessions.pop(session_id, None)
            self._budgets.pop(session_id, None)
            self._bindings.pop(session_id, None)
            return False
        # Wire 1.11.0: a session replayed with a different credential is rejected without
        # evicting the legitimate owner's live session.
        if self._bindings.get(session_id, "") != binding:
            return False
        return True

    def delete(self, session_id: Optional[str]) -> bool:
        if not session_id:
            return False
        self._budgets.pop(session_id, None)
        self._bindings.pop(session_id, None)
        return self._sessions.pop(session_id, None) is not None

    def count(self) -> int:
        return len(self._sessions)


EMPTY_LOCK_GRACE_SECONDS = 2.0
RECLAIM_STALE_SECONDS = 5.0


def tokensafe_home_dir(home: Optional[str] = None) -> str:
    configured = (os.environ.get("TOKENSAFE_HOME") or "").strip()
    if configured:
        return os.path.abspath(configured)
    if home and home.strip():
        return os.path.abspath(home)
    return os.path.join(os.path.expanduser("~"), ".tokensafe")


def lock_path_for_file(file_path: str, home: Optional[str] = None) -> str:
    """Canonical cross-language lock path: $TOKENSAFE_HOME/locks/<sha256(realpath(abs))[:16]>.lock."""
    canonical = os.path.realpath(os.path.abspath(file_path))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return os.path.join(tokensafe_home_dir(home), "locks", f"{digest}.lock")


def is_pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        return True
    try:
        os.kill(pid, 0)
        return True
    except OSError as exc:
        return exc.errno == errno.EPERM


def _read_lock_metadata(lock_path: str) -> Optional[dict]:
    try:
        with open(lock_path, "r", encoding="utf-8") as handle:
            raw = handle.read().strip()
        if not raw:
            return None
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except (OSError, ValueError):
        return None


def _is_lock_stale(lock_path: str, stale_seconds: float) -> bool:
    try:
        stat_info = os.stat(lock_path)
    except OSError:
        return False
    info = _read_lock_metadata(lock_path)
    if info is not None:
        pid = info.get("pid")
        if isinstance(pid, int) and pid > 0 and os.name != "nt" and not is_pid_alive(pid):
            return True
        started_at = info.get("startedAt")
        if isinstance(started_at, (int, float)) and started_at > 0:
            if (time.time() * 1000.0 - float(started_at)) > stale_seconds * 1000.0:
                return True
        return False
    grace = max(stale_seconds, EMPTY_LOCK_GRACE_SECONDS)
    return (time.time() - stat_info.st_mtime) > grace


def _release_lock_if_owner(lock_path: str, token: str) -> None:
    info = _read_lock_metadata(lock_path)
    if info is None or info.get("token") in (None, "", token):
        try:
            os.unlink(lock_path)
        except OSError:
            pass


def _try_acquire_reclaim_guard(reclaim_path: str) -> Optional[int]:
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    try:
        return os.open(reclaim_path, flags, 0o600)
    except FileExistsError:
        try:
            if (time.time() - os.stat(reclaim_path).st_mtime) > RECLAIM_STALE_SECONDS:
                os.unlink(reclaim_path)
                return os.open(reclaim_path, flags, 0o600)
        except OSError:
            return None
        return None
    except OSError:
        return None


def _try_reclaim_stale_lock(lock_path: str, stale_seconds: float) -> bool:
    if not _is_lock_stale(lock_path, stale_seconds):
        return False
    reclaim_path = lock_path + ".reclaim"
    guard_fd = _try_acquire_reclaim_guard(reclaim_path)
    if guard_fd is None:
        return False
    try:
        if not os.path.exists(lock_path):
            return True
        if not _is_lock_stale(lock_path, stale_seconds):
            return False
        os.unlink(lock_path)
        return True
    except OSError:
        return False
    finally:
        try:
            os.close(guard_fd)
        except OSError:
            pass
        try:
            os.unlink(reclaim_path)
        except OSError:
            pass


@contextmanager
def acquire_lockfile(lock_path: str, timeout_seconds: float = 5.0, stale_seconds: float = 60.0):
    """Canonical O_EXCL JSON lockfile with .reclaim guard and owner-token release."""
    os.makedirs(os.path.dirname(lock_path) or ".", mode=0o700, exist_ok=True)
    token = secrets.token_hex(16)
    payload = json.dumps({"pid": os.getpid(), "startedAt": int(time.time() * 1000), "token": token}).encode("utf-8")
    deadline = time.monotonic() + timeout_seconds
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    acquired = False
    while not acquired:
        try:
            fd = os.open(lock_path, flags, 0o600)
            try:
                view = memoryview(payload)
                written = 0
                while written < len(view):
                    n = os.write(fd, view[written:])
                    if n <= 0:
                        break
                    written += n
            finally:
                os.close(fd)
            acquired = True
        except FileExistsError:
            if _try_reclaim_stale_lock(lock_path, stale_seconds):
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out acquiring lock {lock_path}")
            time.sleep(0.01)
    try:
        yield
    finally:
        _release_lock_if_owner(lock_path, token)


def descriptor_path(project_root: str, home: Optional[str] = None) -> str:
    """~/.tokensafe/runtimes/<sha256(realpath(project_root))[:16]>.json (spec §9.2)."""
    root = tokensafe_home_dir(home)
    digest = hashlib.sha256(os.path.realpath(project_root).encode("utf-8")).hexdigest()[:16]
    return os.path.join(root, "runtimes", f"{digest}.json")


def _read_registry(path: str) -> dict:
    import json

    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        # A missing or corrupt registry must not block starting a runtime.
        return {}


def _write_registry(path: str, registry: dict) -> None:
    """Atomically publishes the registry: temp file 0600, then ``os.replace``.

    Writing in place leaves a window where the token-bearing descriptor is
    world-readable (``open()`` honours the umask); a same-directory temp file
    created 0600 and renamed over the target has no such window.
    """
    import json
    import tempfile

    directory = os.path.dirname(path) or "."
    fd, tmp_path = tempfile.mkstemp(prefix=".tokensafe-", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(registry, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def write_descriptor(
    project_root: str,
    url: str,
    name: str,
    version: str,
    session_token: str = "",
    observe_levels: Optional[list] = None,
    transports: Optional[list] = None,
) -> str:
    """Registers this runtime in the workspace discovery registry (mode 0600).

    The file is keyed by profile (spec §9.2): a React frontend served by `tokensafe dev`
    and this backend share one file, so a backend write preserves the frontend entry.
    """
    path = descriptor_path(project_root)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    with acquire_lockfile(path + ".lock", timeout_seconds=10.0, stale_seconds=10.0):
        registry = _read_registry(path)
        registry["backend"] = {
            "type": "backend",
            "name": name,
            "version": version,
            "url": url,
            "pid": os.getpid(),
            "authToken": session_token,
            # Legacy alias for one MINOR (§9.2, wire 1.11.0).
            "sessionToken": session_token,
            "workspace": os.path.realpath(project_root),
            "capabilities": {
                "observeLevels": observe_levels or ["L0", "L1", "L2", "L3", "L4"],
                "transports": transports or ["http"],
            },
            "startedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        registry["workspaceRoot"] = os.path.realpath(project_root)
        registry["pid"] = os.getpid()
        registry["updatedAt"] = int(time.time() * 1000)
        _write_registry(path, registry)
    return path


def delete_descriptor(project_root: str) -> None:
    """Removes only this runtime's entry; other profiles keep the file alive."""
    path = descriptor_path(project_root)
    if not os.path.exists(path):
        return
    with acquire_lockfile(path + ".lock", timeout_seconds=10.0, stale_seconds=10.0):
        registry = _read_registry(path)
        if not registry:
            return
        backend = registry.get("backend")
        if isinstance(backend, dict):
            owner_pid = backend.get("pid")
            if isinstance(owner_pid, int) and owner_pid > 0 and owner_pid != os.getpid() and is_pid_alive(owner_pid):
                return
        registry.pop("backend", None)
        if "frontend" in registry:
            _write_registry(path, registry)
        else:
            try:
                os.unlink(path)
            except OSError:
                pass

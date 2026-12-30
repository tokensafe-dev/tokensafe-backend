"""
Auto-discovery file registration for TokenSafe MCP Gateway.
"""

import json
import os
import tempfile
from datetime import datetime, timezone
from typing import Optional

from tokensafe_python.core.session import acquire_lockfile, is_pid_alive
from tokensafe_python.protocol import PROTOCOL_VERSION


class DiscoveryManager:
    """Writes runtime discovery beacons (.tokensafe/runtime.json) for zero-config discovery."""

    def __init__(self, project_root: Optional[str] = None):
        self._project_root = project_root or os.getcwd()
        self._registered_files = []

    @property
    def project_root(self) -> str:
        """Absolute project root used for OCC source edits and discovery beacons."""
        return self._project_root

    def register_runtime(
        self,
        framework: str = "fastapi",
        host: str = "127.0.0.1",
        port: int = 8000,
        endpoint_path: str = "/__oumv/rpc",
        metadata: Optional[dict] = None,
        session_token: Optional[str] = None,
    ):
        """Writes in-repo beacons only where the project already opted in.

        Discovery normally goes through the global registry
        (~/.tokensafe/runtimes/<hash>.json, spec §9.2) written by the adapter.
        Writing `.tokensafe/runtime.json` into a retrofit repository would leave a
        trace, so it happens only when that directory already exists (a generated
        project or an explicit opt-in); nothing is created here.
        """
        payload = {
            "type": "backend",
            "framework": framework,
            "host": host,
            "port": port,
            "url": f"http://{host}:{port}{endpoint_path}",
            "rpc_endpoint": f"http://{host}:{port}{endpoint_path}",
            "protocol_version": PROTOCOL_VERSION,
            "session_token": session_token,
            "pid": os.getpid(),
            "started_at": datetime.now(timezone.utc).isoformat(),
            "status": "running",
            "metadata": metadata or {},
        }

        # Existing opt-in directories only (never mkdir): no trace in a clean repo.
        for dirname in (".tokensafe", ".oumv"):
            dirpath = os.path.join(self._project_root, dirname)
            if not os.path.isdir(dirpath):
                continue
            try:
                filepath = os.path.join(dirpath, "runtime.json")
                with acquire_lockfile(filepath + ".lock", timeout_seconds=5.0, stale_seconds=10.0):
                    fd, tmp_path = tempfile.mkstemp(prefix=".runtime-", suffix=".tmp", dir=dirpath)
                    try:
                        with os.fdopen(fd, "w", encoding="utf-8") as f:
                            json.dump(payload, f, indent=2)
                        os.chmod(tmp_path, 0o600)
                        os.replace(tmp_path, filepath)
                    except BaseException:
                        try:
                            os.unlink(tmp_path)
                        except OSError:
                            pass
                        raise
                self._registered_files.append(filepath)
            except Exception:
                pass

    def unregister_runtime(self):
        """Removes written discovery descriptors on server shutdown if owned by this PID."""
        for filepath in self._registered_files:
            try:
                if not os.path.exists(filepath):
                    continue
                with acquire_lockfile(filepath + ".lock", timeout_seconds=5.0, stale_seconds=10.0):
                    if not os.path.exists(filepath):
                        continue
                    try:
                        with open(filepath, "r", encoding="utf-8") as f:
                            data = json.load(f)
                        owner_pid = data.get("pid") if isinstance(data, dict) else None
                        if isinstance(owner_pid, int) and owner_pid > 0 and owner_pid != os.getpid() and is_pid_alive(owner_pid):
                            continue
                    except (OSError, ValueError):
                        pass
                    os.remove(filepath)
            except Exception:
                pass
        self._registered_files = []

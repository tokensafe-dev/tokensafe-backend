"""§3 (wire 1.6.0) cooperative cancellation.

A runtime that advertises ``sessions.cancel`` must track the requests it is
currently executing. ``oumv/cancel`` flips the entry's flag (and terminates the
child process a build is waiting on); the cancelled request answers -32008 with
``data.reason="cancelled"``. An unknown requestId stays a result — cancellation
is best-effort by design and never an error.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

# How long a finished request stays known, so a late cancel answers `finished`.
FINISHED_TTL_SECONDS = 60.0


@dataclass
class InFlightRequest:
    """One request that is observably executing."""

    request_id: str
    session_id: str
    cancelled: bool = False
    done: bool = False
    # The build subprocess, when the runtime is waiting on one.
    process: Optional[object] = None

    def attach_process(self, process: object) -> None:
        """Publishes the child process; a cancel that arrived first kills it at once."""
        self.process = process
        if self.cancelled:
            try:
                process.kill()  # type: ignore[attr-defined]
            except Exception:
                pass

    def cancel(self) -> None:
        """Marks the request cancelled and stops a running build."""
        self.cancelled = True
        process = self.process
        if process is None:
            return
        try:
            process.terminate()  # type: ignore[attr-defined]
        except Exception:
            return
        # A command that ignores SIGTERM is still stopped shortly after; the build
        # loop re-checks the flag, so a kill here only shortens the wait.
        try:
            process.kill()  # type: ignore[attr-defined]
        except Exception:
            pass


class CancellationRegistry:
    """Per-runtime requestId -> in-flight entry map keyed by (session, requestId)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: Dict[Tuple[str, str], InFlightRequest] = {}
        self._last_active: Dict[str, str] = {}
        self._finished: Dict[Tuple[str, str], float] = {}

    def begin(self, session_id: str, request_id: str) -> InFlightRequest:
        """Registers a request, or returns the entry a binding already published.

        A binding may register a request before the dispatcher sees it (WSGI has
        no shared event loop, so it registers while parsing the body). Re-entering
        must keep that entry — replacing it would drop a cancel that already
        landed and leave the request unaddressable.
        """
        with self._lock:
            self._prune_locked()
            existing = self._active.get((session_id, request_id))
            if existing is not None:
                return existing
            entry = InFlightRequest(request_id=request_id, session_id=session_id)
            self._active[(session_id, request_id)] = entry
            self._last_active[session_id] = request_id
        return entry

    def wait_for(self, session_id: str, request_id: str, timeout: float) -> bool:
        """Waits (bounded) until the target is known as active or finished.

        A cancel and the request it targets travel on separate connections, and a
        threaded WSGI server may dispatch them in either order. Waiting here lets
        a cancel that arrived first still reach the request instead of answering
        `cancelled=false` to a request the client knows is in flight.
        """
        key = (str(session_id or ""), str(request_id or ""))
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            with self._lock:
                self._prune_locked()
                if key in self._active or key in self._finished:
                    return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.002)

    def end(self, entry: InFlightRequest) -> None:
        entry.done = True
        key = (entry.session_id, entry.request_id)
        with self._lock:
            if self._active.get(key) is entry:
                self._active.pop(key, None)
                self._finished[key] = time.monotonic()
            if self._last_active.get(entry.session_id) == entry.request_id:
                self._last_active.pop(entry.session_id, None)

    def find(self, session_id: Optional[str], request_id: Optional[str]) -> Optional[InFlightRequest]:
        with self._lock:
            return self._active.get((str(session_id or ""), str(request_id or "")))

    def cancel(self, session_id: str, request_id: str, target_last: bool = False) -> Dict[str, object]:
        """§3 result shape: cancelled, finished, or an unknown id as a plain result."""
        with self._lock:
            self._prune_locked()
            effective = request_id
            if not effective and target_last:
                effective = self._last_active.get(session_id, "")
            if not effective:
                return {"cancelled": False, "finished": True} if target_last else {"cancelled": False}
            entry = self._active.get((session_id, effective))
            if entry is not None:
                entry.cancel()
                return {"cancelled": True, "requestId": effective}
            if (session_id, effective) in self._finished:
                return {"cancelled": False, "requestId": effective, "finished": True}
            return {"cancelled": False, "requestId": effective}

    def _prune_locked(self) -> None:
        cutoff = time.monotonic() - FINISHED_TTL_SECONDS
        for key, finished_at in list(self._finished.items()):
            if finished_at < cutoff:
                self._finished.pop(key, None)

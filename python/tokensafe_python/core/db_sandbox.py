"""
Database transactional sandbox (spec §4.5).

The runtime does not own the application's ORM session, so it cannot transparently
open a transaction around a dispatched request: a connection it opened would be a
different transaction from the one the app's session uses. The adopter therefore
supplies an explicit ``sandbox_run(dispatch)`` hook that opens one transaction on
the application's own session, runs the whole dispatch inside it and always rolls
it back. ``rolledBack`` is reported only from that hook's outcome.

SQLAlchemy query counting stays here for ``dbDiff.queries`` (observation), but it
is never used as rollback evidence: any connection of the engine can raise a
``rollback`` event, including a read-only one closing at the end of a request.
"""

import inspect
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional


@dataclass
class SandboxOutcome:
    """What the adopter's sandbox hook observed for one verify window."""

    rolled_back: bool
    queries: Optional[int] = None


SandboxRun = Callable[[Callable[[], Awaitable[Any]]], Any]


class DBSandbox:
    """Wraps the adopter's transaction hook and records executed SQL queries."""

    def __init__(self, engine: Optional[Any] = None, run: Optional[SandboxRun] = None):
        self._engine = engine
        self._run = run
        self._query_log: List[Dict[str, Any]] = []
        self._is_recording = False
        self._setup_listeners()

    def has_engine(self) -> bool:
        """Returns True when a SQLAlchemy engine is wired into the sandbox."""
        return self._engine is not None

    def has_run_hook(self) -> bool:
        """True only when the adopter supplied the transaction hook (spec §4.5)."""
        return self._run is not None

    async def run(self, dispatch: Callable[[], Awaitable[Any]]) -> SandboxOutcome:
        """Runs ``dispatch`` inside the adopter's transaction and reports its outcome.

        The hook may be synchronous or asynchronous; both forms are awaited here.
        A hook that returns a plain bool, a ``SandboxOutcome`` or a mapping with
        ``rolled_back`` is accepted, so a minimal adopter never has to import this
        module just to answer.
        """
        if self._run is None:
            raise RuntimeError("no sandbox_run hook is wired")
        outcome = self._run(dispatch)
        if inspect.isawaitable(outcome):
            outcome = await outcome
        if isinstance(outcome, SandboxOutcome):
            return outcome
        if isinstance(outcome, dict):
            return SandboxOutcome(bool(outcome.get("rolled_back")), outcome.get("queries"))
        return SandboxOutcome(bool(outcome))

    def _setup_listeners(self):
        """Attaches query-execution listeners to the SQLAlchemy engine, if available."""
        if not self._engine:
            return

        try:
            from sqlalchemy import event

            target = getattr(self._engine, "sync_engine", self._engine)

            @event.listens_for(target, "before_cursor_execute")
            def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
                if self._is_recording:
                    self._query_log.append({
                        "sql": statement,
                        "parameters": parameters,
                        "timestamp": time.time(),
                        "executemany": executemany,
                    })
        except Exception:
            pass

    def start_recording(self):
        self._query_log = []
        self._is_recording = True

    def stop_recording(self) -> List[Dict[str, Any]]:
        self._is_recording = False
        log = list(self._query_log)
        self._query_log = []
        return log


    def get_table_diffs(self) -> List[Dict[str, Any]]:
        """Returns PII-free DML table counters from recorded queries (TS-INT-13)."""
        from tokensafe_python.core.db_constraints import summarize_table_diffs
        return summarize_table_diffs([str(q.get("sql") or "") for q in self._query_log])

    def check_deferred_constraints(self, conn: Any) -> Dict[str, Any]:
        """Attempts SET CONSTRAINTS ALL IMMEDIATE before ROLLBACK (TS-INT-14)."""
        from tokensafe_python.core.db_constraints import normalize_constraint_error
        try:
            cur = conn.cursor() if hasattr(conn, "cursor") else conn
            cur.execute("SET CONSTRAINTS ALL IMMEDIATE")
            return {"deferredChecked": True, "violation": None}
        except Exception as exc:
            cv = normalize_constraint_error(exc)
            if cv:
                return {"deferredChecked": True, "violation": cv}
            return {"deferredChecked": False, "violation": None}

    def check_sqlite_foreign_keys(self, conn: Any) -> Optional[bool]:
        """Checks SQLite PRAGMA foreign_keys status (TS-INT-15)."""
        try:
            cur = conn.cursor() if hasattr(conn, "cursor") else conn
            cur.execute("PRAGMA foreign_keys")
            row = cur.fetchone()
            return bool(row and row[0])
        except Exception:
            return None

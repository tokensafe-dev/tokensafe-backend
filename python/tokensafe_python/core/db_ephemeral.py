"""Ephemeral disposable DB sandbox and SQLite cloning helpers (TS-INT-20)."""

from __future__ import annotations

import os
import shutil
import tempfile
import uuid
from contextlib import contextmanager
from typing import Callable, Iterator


@contextmanager
def clone_sqlite_file(src_path: str) -> Iterator[str]:
    """Copies a SQLite database to a temp file for real-COMMIT isolated runs, cleaning up on exit."""
    dst_path = os.path.join(tempfile.gettempdir(), f"tokensafe_eph_{uuid.uuid4().hex}.db")
    shutil.copy2(src_path, dst_path)
    try:
        yield dst_path
    finally:
        for suffix in ("", "-wal", "-shm"):
            p = dst_path + suffix
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass


def classify_fault_origin(exc: BaseException, tb_text: str = "") -> str:
    """Classifies whether a failure originated in sandbox, oumv_adapter, or application (TS-INT-21)."""
    hay = f"{exc}\n{tb_text}".lower()
    if "db_sandbox" in hay or "sandbox" in hay:
        return "sandbox"
    if "tokensafe_python." in hay:
        return "oumv_adapter"
    return "application"


def with_savepoint(conn, name: str, fn: Callable[[], object]):
    """Executes fn inside a SQL SAVEPOINT so nested operations cannot commit the outer rollback tx (TS-INT-15)."""
    safe = "tokensafe_sp_" + "".join(c for c in (name or "default") if c.isalnum() or c == "_")
    cur = conn.cursor() if hasattr(conn, "cursor") else conn
    cur.execute(f"SAVEPOINT {safe}")
    try:
        res = fn()
        cur.execute(f"RELEASE SAVEPOINT {safe}")
        return res
    except Exception:
        try:
            cur.execute(f"ROLLBACK TO SAVEPOINT {safe}")
            cur.execute(f"RELEASE SAVEPOINT {safe}")
        except Exception:
            pass
        raise

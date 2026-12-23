"""PII-free DB constraint normalizer and semantic table diff summarizer (TS-INT-13, TS-INT-16)."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

_RE_PG_CONSTRAINT = re.compile(r'constraint\s+"([^"]+)"', re.IGNORECASE)
_RE_PG_TABLE = re.compile(r'on\s+(?:relation|table)\s+"([^"]+)"', re.IGNORECASE)
_RE_PG_COL = re.compile(r'column\s+"([^"]+)"', re.IGNORECASE)
_RE_SQLITE_NOT_NULL = re.compile(r'NOT NULL constraint failed:\s*([A-Za-z0-9_]+)\.([A-Za-z0-9_]+)', re.IGNORECASE)
_RE_SQLITE_UNIQUE = re.compile(r'UNIQUE constraint failed:\s*([A-Za-z0-9_]+)\.([A-Za-z0-9_]+)', re.IGNORECASE)
_RE_SQLITE_CHECK = re.compile(r'CHECK constraint failed:\s*([A-Za-z0-9_]+)', re.IGNORECASE)
_RE_MYSQL_DUP = re.compile(r"Duplicate entry .* for key '([^']+)'", re.IGNORECASE)
_RE_MYSQL_NULL = re.compile(r"Column '([^']+)' cannot be null", re.IGNORECASE)
_RE_INSERT = re.compile(r'^\s*INSERT\s+(?:OR\s+\w+\s+|IGNORE\s+)?INTO\s+["`]?([A-Za-z0-9_.]+)["`]?(?:\s*\(([^)]+)\))?', re.IGNORECASE)
_RE_UPDATE = re.compile(r'^\s*UPDATE\s+["`]?([A-Za-z0-9_.]+)["`]?', re.IGNORECASE)
_RE_DELETE = re.compile(r'^\s*DELETE\s+FROM\s+["`]?([A-Za-z0-9_.]+)["`]?', re.IGNORECASE)


def normalize_constraint_error(err: Any) -> Optional[Dict[str, str]]:
    if err is None:
        return None
    msg = str(err)
    low = msg.lower()
    m = _RE_SQLITE_NOT_NULL.search(msg)
    if m:
        return {"kind": "not_null", "table": m.group(1), "column": m.group(2)}
    m = _RE_SQLITE_UNIQUE.search(msg)
    if m:
        return {"kind": "unique", "table": m.group(1), "column": m.group(2)}
    if "foreign key constraint failed" in low:
        return {"kind": "foreign_key"}
    m = _RE_SQLITE_CHECK.search(msg)
    if m:
        return {"kind": "check", "constraint": m.group(1)}

    cv: Optional[Dict[str, str]] = None
    if "23502" in msg or "violates not-null constraint" in low:
        cv = {"kind": "not_null", "sqlState": "23502"}
    elif "23503" in msg or "violates foreign key constraint" in low:
        cv = {"kind": "foreign_key", "sqlState": "23503"}
    elif "23505" in msg or "violates unique constraint" in low or "duplicate key value" in low:
        cv = {"kind": "unique", "sqlState": "23505"}
    elif "23514" in msg or "violates check constraint" in low:
        cv = {"kind": "check", "sqlState": "23514"}
    elif "1048" in msg or _RE_MYSQL_NULL.search(msg):
        cv = {"kind": "not_null"}
        mm = _RE_MYSQL_NULL.search(msg)
        if mm:
            cv["column"] = mm.group(1)
    elif "1062" in msg or _RE_MYSQL_DUP.search(msg):
        cv = {"kind": "unique"}
        mm = _RE_MYSQL_DUP.search(msg)
        if mm:
            cv["constraint"] = mm.group(1)
    elif "1451" in msg or "1452" in msg:
        cv = {"kind": "foreign_key"}
    elif "3819" in msg:
        cv = {"kind": "check"}
    if not cv:
        return None
    for rx, key in ((_RE_PG_CONSTRAINT, "constraint"), (_RE_PG_TABLE, "table"), (_RE_PG_COL, "column")):
        if key not in cv:
            mm = rx.search(msg)
            if mm:
                cv[key] = mm.group(1)
    return cv


def summarize_table_diffs(statements: List[str]) -> List[Dict[str, Any]]:
    by_table: Dict[str, Dict[str, Any]] = {}
    for stmt in statements or []:
        m = _RE_INSERT.match(stmt)
        if m:
            t = m.group(1)
            td = by_table.setdefault(t, {"table": t, "inserted": 0, "updated": 0, "deleted": 0, "columns": []})
            td["inserted"] += 1
            if m.group(2):
                for raw in m.group(2).split(","):
                    col = raw.strip().strip('"` ')
                    if col and col not in td["columns"]:
                        td["columns"].append(col)
            continue
        m = _RE_UPDATE.match(stmt)
        if m:
            t = m.group(1)
            by_table.setdefault(t, {"table": t, "inserted": 0, "updated": 0, "deleted": 0, "columns": []})["updated"] += 1
            continue
        m = _RE_DELETE.match(stmt)
        if m:
            t = m.group(1)
            by_table.setdefault(t, {"table": t, "inserted": 0, "updated": 0, "deleted": 0, "columns": []})["deleted"] += 1
    return list(by_table.values())

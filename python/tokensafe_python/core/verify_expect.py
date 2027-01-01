"""Declarative assertion evaluator for Python OUMV verify `expect` blocks (TS-INT-10)."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

_MISSING = object()


def _resolve_path(data: Any, path: str) -> Any:
    p = (path or "").strip()
    if p.startswith("$."):
        p = p[2:]
    elif p == "$":
        return data
    cur = data
    for tok in re.findall(r'[^.\[\]]+|\[\d+\]', p):
        if tok.startswith("[") and tok.endswith("]"):
            idx = int(tok[1:-1])
            if isinstance(cur, (list, tuple)) and 0 <= idx < len(cur):
                cur = cur[idx]
            else:
                return _MISSING
        elif isinstance(cur, dict) and tok in cur:
            cur = cur[tok]
        else:
            return _MISSING
    return cur


def _eval_pred(actual: Any, op: str, expected: Any) -> bool:
    if op == "exists":
        want = True if expected is None else bool(expected)
        return (actual is not _MISSING) == want
    if actual is _MISSING:
        return op == "neq"
    if op == "eq":
        return actual == expected
    if op == "neq":
        return actual != expected
    if op == "contains":
        return isinstance(actual, (str, list, tuple, set, dict)) and expected in actual
    if op == "in":
        return isinstance(expected, (str, list, tuple, set, dict)) and actual in expected
    if op == "regex":
        return bool(re.search(str(expected), str(actual)))
    if op in ("gt", "gte", "lt", "lte") and isinstance(actual, (int, float)) and not isinstance(actual, bool) and isinstance(expected, (int, float)):
        return {"gt": actual > expected, "gte": actual >= expected, "lt": actual < expected, "lte": actual <= expected}[op]
    if op == "type":
        t = str(expected).lower()
        return (
            (t == "null" and actual is None)
            or (t in ("bool", "boolean") and isinstance(actual, bool))
            or (t in ("int", "integer") and isinstance(actual, int) and not isinstance(actual, bool))
            or (t in ("number", "float") and isinstance(actual, (int, float)) and not isinstance(actual, bool))
            or (t in ("str", "string") and isinstance(actual, str))
            or (t in ("array", "list") and isinstance(actual, list))
            or (t in ("object", "dict") and isinstance(actual, dict))
        )
    return False


def evaluate_expect(
    expect: Optional[Dict[str, Any]],
    status_code: Optional[int] = None,
    body: Any = None,
    state: Optional[Dict[str, Any]] = None,
) -> Tuple[str, List[Dict[str, Any]]]:
    if not isinstance(expect, dict) or not expect:
        return "not_checked", []
    mismatches: List[Dict[str, Any]] = []
    if "statusCode" in expect and expect["statusCode"] is not None:
        want = expect["statusCode"]
        allowed = want if isinstance(want, list) else [want]
        if status_code not in allowed:
            mismatches.append({"path": "statusCode", "op": "in" if isinstance(want, list) else "eq", "expected": want, "received": status_code, "message": f"Expected statusCode {want}, received {status_code}"})
    for path, exp_val in (expect.get("fields") or {}).items():
        actual = _resolve_path(body, path)
        if actual is _MISSING or actual != exp_val:
            mismatches.append({"path": path, "op": "eq", "expected": exp_val, "received": None if actual is _MISSING else actual, "message": f"Expected {path} == {exp_val!r}"})
    for pred in (expect.get("predicates") or []):
        path, op, exp_val = str(pred.get("path") or ""), str(pred.get("op") or "eq"), pred.get("value")
        actual = _resolve_path(body, path)
        if not _eval_pred(actual, op, exp_val):
            mismatches.append({"path": path, "op": op, "expected": exp_val, "received": None if actual is _MISSING else actual, "message": f"Predicate failed: {path} {op} {exp_val!r}"})
    for k, exp_val in (expect.get("state") or {}).items():
        actual = _resolve_path(state or {}, k)
        if actual is _MISSING or actual != exp_val:
            mismatches.append({"path": f"state.{k}", "op": "eq", "expected": exp_val, "received": None if actual is _MISSING else actual, "message": f"Expected state.{k} == {exp_val!r}"})
    if mismatches:
        return "failed", mismatches
    # This runtime does not execute sqlInvariants; an assertion nobody ran is not a pass.
    return ("not_checked" if expect.get("sqlInvariants") else "passed"), []

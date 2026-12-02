"""Language-neutral OUMV conformance runner (spec §10).

Executes the canonical cases from ``agent-oumv/fixtures/conformance-cases.json``
through any JSON-RPC transport and derives the conformance level a runtime
actually attains. Reports are the certification artifact: a level claim without
a reproducible passing run is not a certification.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional
from urllib import request as urlrequest
from urllib.error import HTTPError, URLError

SPEC_VERSION = "1.11.0"


@dataclass
class Markers:
    """Concrete values substituted for ``${MARKER}`` placeholders."""

    fixture_file: str
    missing_file: str
    new_file: str
    edit_target: str
    edit_version: str
    edit_content: str = "value = 42\n"
    # Wire 1.3.0: the version of edit_content once written, and the text a
    # mode=patch hunk splices over it (the whole content, replaced).
    edit_content_version: str = "sha256:" + __import__("hashlib").sha256(b"value = 42\n").hexdigest()
    patch_replacement: str = "# patched by conformance\nvalue = 42\n"
    broken_content: str = "def broken(:\n"
    l2_target: str = ""
    l3_target: str = ""
    verify_target: str = ""
    symbol_file: str = ""
    symbol_name: str = ""
    symbol_replacement: str = ""
    symbol_version: str = ""
    symbol_file_content: str = ""
    delete_file: str = ""
    delete_version: str = ""
    rename_source: str = ""
    rename_target: str = ""
    rename_version: str = ""
    # Fixtures v9: the target a sandbox capability case dispatches against.
    sandbox_target: str = "POST /__oumv_sandbox_probe"
    # Fixtures v10: the two files an applyEdit batch creates, and their content.
    batch_file_a: str = "__oumv_conformance_batch_a.py"
    batch_file_b: str = "__oumv_conformance_batch_b.py"
    batch_content: str = "value = 7\n"
    # Fixtures v12: the §4.1 freshness token captured from the runtime's observe.
    workspace_version: str = ""
    # Fixtures v22: a BOM+CRLF text target, its exact content and raw-byte version.
    bom_crlf_file: str = "__oumv_conformance_bom_crlf.txt"
    bom_crlf_content: str = "\ufeffvalue = 1\r\n"
    bom_crlf_version: str = "sha256:" + __import__("hashlib").sha256(
        "\ufeffvalue = 1\r\n".encode("utf-8")
    ).hexdigest()
    # Fixtures v22: a workspace symlink that resolves outside the root.
    symlink_file: str = "__oumv_conformance_symlink.txt"
    symlink_outside: str = "../oumv_conformance_outside.txt"
    # fixtures v27: an unparsed (.txt) file the uniqueness case creates itself.
    duplicate_file: str = "__oumv_conformance_duplicate.txt"

    def substitute(self, params: Dict[str, Any]) -> Dict[str, Any]:
        replacements = {
            "${FIXTURE_FILE}": self.fixture_file,
    "${NEW_FILE}": self.new_file,
            "${MISSING_FILE}": self.missing_file,
            "${EDIT_TARGET_FILE}": self.edit_target,
            "${EDIT_TARGET_VERSION}": self.edit_version,
            "${EDIT_CONTENT}": self.edit_content,
            "${EDIT_CONTENT_VERSION}": self.edit_content_version,
            "${PATCH_REPLACEMENT}": self.patch_replacement,
            "${BROKEN_CONTENT}": self.broken_content,
            "${L2_TARGET}": self.l2_target,
            "${L3_TARGET}": self.l3_target,
            "${VERIFY_TARGET}": self.verify_target,
            "${SYMBOL_FILE}": self.symbol_file,
            "${SYMBOL_NAME}": self.symbol_name,
            "${SYMBOL_REPLACEMENT}": self.symbol_replacement,
            "${SYMBOL_VERSION}": self.symbol_version,
            "${SYMBOL_FILE_CONTENT}": self.symbol_file_content,
            "${DELETE_FILE}": self.delete_file,
            "${DELETE_VERSION}": self.delete_version,
            "${RENAME_SOURCE}": self.rename_source,
            "${RENAME_TARGET}": self.rename_target,
            "${RENAME_VERSION}": self.rename_version,
            "${SANDBOX_TARGET}": self.sandbox_target,
            "${BATCH_FILE_A}": self.batch_file_a,
            "${BATCH_FILE_B}": self.batch_file_b,
            "${BATCH_CONTENT}": self.batch_content,
            "${WORKSPACE_VERSION}": self.workspace_version,
            "${BOM_CRLF_FILE}": self.bom_crlf_file,
            "${BOM_CRLF_CONTENT}": self.bom_crlf_content,
            "${BOM_CRLF_VERSION}": self.bom_crlf_version,
            "${SYMLINK_FILE}": self.symlink_file,
            "${SYMLINK_OUTSIDE}": self.symlink_outside,
            "${DUPLICATE_FILE}": self.duplicate_file,
        }
        def walk(value: Any) -> Any:
            if isinstance(value, str):
                for marker, replacement in replacements.items():
                    value = value.replace(marker, replacement)
                return value
            if isinstance(value, list):
                return [walk(item) for item in value]
            if isinstance(value, dict):
                return {key: walk(item) for key, item in value.items()}
            return value

        return {key: walk(value) for key, value in params.items()}

    def substitute_text(self, text: str) -> str:
        """Applies the marker table to one string (expectations too)."""
        return self.substitute({"value": text})["value"]


def version_of(content: bytes) -> str:
    """Returns the sha256 OCC token for content."""
    return "sha256:" + hashlib.sha256(content).hexdigest()


def load_cases(path: str | Path) -> Dict[str, Any]:
    """Loads and minimally validates a fixture file."""
    spec = json.loads(Path(path).read_text(encoding="utf-8"))
    cases = spec.get("cases") or []
    if not cases:
        raise ValueError(f"fixture {path} contains no cases")
    return spec


def _json_path(data: Any, path: str) -> Any:
    current = data
    for part in path.split("."):
        if isinstance(current, list):
            try:
                index = int(part)
            except ValueError:
                raise KeyError(path)
            if index < 0 or index >= len(current):
                raise KeyError(path)
            current = current[index]
            continue
        if not isinstance(current, dict) or part not in current:
            raise KeyError(path)
        current = current[part]
    return current


def _check(case: Dict[str, Any], body: Dict[str, Any], markers: Markers) -> str:
    """Evaluates every expectation a case declares; returns "" on success."""
    expected_error = case.get("expectError")
    if expected_error:
        error = body.get("error")
        if not error:
            return f"expected error code {expected_error['code']}, got result"
        if error.get("code") != expected_error["code"]:
            return f"expected error code {expected_error['code']}, got {error.get('code')} ({error.get('message')})"
        for key, want in (expected_error.get("data") or {}).items():
            if isinstance(want, str):
                want = markers.substitute_text(want)
            got = (error.get("data") or {}).get(key)
            if got != want:
                return f"error data.{key} must be {want!r}, got {got!r}"
        return ""

    if body.get("error"):
        err = body["error"]
        return f"expected success, got error {err.get('code')}: {err.get('message')}"

    result = body.get("result")
    for path in case.get("expectResultFields", []):
        try:
            _json_path(result, path)
        except KeyError:
            return f"result missing expected field {path!r}: {result}"
    if case.get("expectLevelEquals"):
        try:
            level = _json_path(result, "level")
        except KeyError:
            return "result missing level field"
        if level != case["expectLevelEquals"]:
            return f"expected level {case['expectLevelEquals']!r}, got {level!r}"
    if case.get("expectSha256Field"):
        try:
            value = _json_path(result, case["expectSha256Field"])
        except KeyError:
            return f"result missing {case['expectSha256Field']!r}"
        if not (isinstance(value, str) and value.startswith("sha256:") and len(value) == 71):
            return f"{case['expectSha256Field']} must be a sha256 OCC token, got {value!r}"
    if case.get("expectArrayField"):
        try:
            value = _json_path(result, case["expectArrayField"])
        except KeyError:
            return f"result missing {case['expectArrayField']!r}"
        if not isinstance(value, list) or not value:
            return f"{case['expectArrayField']} must be a non-empty array"
    if case.get("expectEvidence"):
        try:
            evidence = _json_path(result, "data.evidence")
        except KeyError:
            return "result must carry evidence metadata at data.evidence"
        if evidence.get("provenance") not in ("runtime", "static", "contract", "inferred", "external"):
            return f"evidence provenance {evidence.get('provenance')!r} is not a spec §6.2 value"
    for path, want in (case.get("expectValues") or {}).items():
        if isinstance(want, str):
            want = markers.substitute_text(want)
        try:
            got = _json_path(result, path)
        except KeyError:
            return f"result missing expected path {path!r}"
        if got != want:
            return f"expected {path}={want!r}, got {got!r}"
    expected_content = case.get("expectVersionMatchesContent")
    if expected_content:
        content = markers.substitute_text(expected_content)
        want = version_of(content.encode("utf-8"))
        if result.get("newVersion") != want:
            return f"version token must match written content: expected {want}, got {result.get('newVersion')}"
    return ""


def attained_level(cases: List[Dict[str, Any]]) -> int:
    """Levels are cumulative; a level must be exercised to be claimed."""
    attained = 0
    for level in (1, 2, 3):
        at_level = [c for c in cases if c["level"] == level]
        if not at_level:
            break
        if any(c["status"] != "passed" for c in cases if c["level"] <= level):
            break
        attained = level
    return attained


def summarize_levels(cases: List[Dict[str, Any]]) -> Dict[str, str]:
    levels: Dict[str, str] = {}
    for level in (1, 2, 3):
        at_level = [c for c in cases if c["level"] == level]
        if not at_level:
            levels[str(level)] = "skipped"
        elif any(c["status"] != "passed" for c in at_level):
            levels[str(level)] = "failed"
        else:
            levels[str(level)] = "passed"
    return levels


def _capability_enabled(capabilities: Dict[str, Any], path: str) -> bool:
    """Walks a dotted capability path and requires literal True."""
    if not path:
        return False
    current: Any = capabilities
    for segment in path.split("."):
        if not isinstance(current, dict):
            return False
        current = current.get(segment)
    return current is True


async def _run_rate_limit_case(
    case: Dict[str, Any],
    post: Callable[[str, Dict[str, Any]], Awaitable[Dict[str, Any]]],
    spec: Dict[str, Any],
    markers: Markers,
) -> Dict[str, Any]:
    """§3.2 (wire 1.8.0): a session that asked for a budget of N answers N calls and
    refuses the next with -32012 + data.reason=rate_limited."""
    outcome = {"id": case["id"], "level": case["level"], "status": "passed", "error": ""}
    requested = int(case["rateLimitRequests"])
    handshake = await post(
        "oumv/handshake",
        {"protocolVersion": spec.get("protocolVersion", SPEC_VERSION), "rateLimitRequests": requested},
    )
    result = handshake.get("result") or {}
    granted = result.get("rateLimit") or {}
    session_id = result.get("sessionId")
    if handshake.get("error"):
        outcome["status"], outcome["error"] = "failed", f"handshake with rateLimitRequests failed: {handshake['error']}"
        return outcome
    if not isinstance(granted.get("requests"), int) or granted["requests"] > requested:
        outcome["status"], outcome["error"] = (
            "failed",
            f"runtime granted rateLimit.requests={granted.get('requests')!r}, expected <= {requested}",
        )
        return outcome
    if not isinstance(granted.get("windowSeconds"), int):
        outcome["status"], outcome["error"] = "failed", "handshake rateLimit.windowSeconds is not an integer"
        return outcome
    total = int(case.get("requests") or (requested + 1))
    for index in range(total):
        params = markers.substitute(case.get("params", {}))
        params["sessionId"] = session_id
        body = await post(case["method"], params)
        if index < requested:
            allowed_case = {key: value for key, value in case.items() if key != "expectError"}
            message = _check(allowed_case, body, markers)
            if message:
                outcome["status"], outcome["error"] = (
                    "failed",
                    f"request {index + 1}/{total} within the granted limit failed: {message}",
                )
                return outcome
        else:
            message = _check(case, body, markers)
            if message:
                outcome["status"], outcome["error"] = "failed", message
            return outcome
    return outcome


async def _cleanup_paths(
    post: Callable[[str, Dict[str, Any]], Awaitable[Dict[str, Any]]],
    paths: Optional[List[Any]],
    markers: Markers,
) -> None:
    """Removes leftover files before a case that creates them (wire 1.5.0)."""
    for raw in paths or []:
        path = markers.substitute_text(str(raw))
        if not path:
            continue
        probe = await post("oumv/getSource", {"path": path})
        version = (probe.get("result") or {}).get("version")
        if not probe.get("error") and isinstance(version, str) and version:
            await post("oumv/applyEdit", {"path": path, "mode": "delete", "expectedVersion": version})


def _references_workspace_version(value: Any) -> bool:
    """True when a case's params need the runtime's live §4.1 token."""

    if isinstance(value, str):
        return "${WORKSPACE_VERSION}" in value
    if isinstance(value, list):
        return any(_references_workspace_version(item) for item in value)
    if isinstance(value, dict):
        return any(_references_workspace_version(item) for item in value.values())
    return False


def _wire_at_least(version: str, floor: str) -> bool:
    """Numeric dotted-version compare; an unknown version never satisfies a floor."""

    if not version:
        return False

    def parse(value: str) -> List[int]:
        parts: List[int] = []
        for chunk in value.split("."):
            try:
                parts.append(int(chunk.strip()))
            except ValueError:
                parts.append(0)
        return (parts + [0, 0, 0])[:3]

    left, right = parse(version), parse(floor)
    for index in range(3):
        if left[index] != right[index]:
            return left[index] > right[index]
    return True


def _normalize_endpoint(value: str) -> str:
    """WS and HTTP certificates probe the same registry entry; loopback aliases match."""
    if value.startswith("wss://"):
        value = "https://" + value[len("wss://"):]
    elif value.startswith("ws://"):
        value = "http://" + value[len("ws://"):]
    value = value.replace("://localhost", "://127.0.0.1", 1)
    return value.rstrip("/")


def _descriptor_probe(discovery: Dict[str, Any]) -> Dict[str, Any]:
    """Reads ~/.tokensafe/runtimes/<sha256(realpath(workspace))[:16]>.json (§9.2)."""
    probe: Dict[str, Any] = {
        "path": "",
        "root": "",
        "base_url": str(discovery.get("base_url") or ""),
        "exists": False,
        "error": "",
    }
    workspace = str(discovery.get("workspace") or "")
    if not workspace:
        probe["error"] = "workspace is not resolvable: empty path"
        return probe
    home = str(
        discovery.get("home")
        or os.environ.get("TOKENSAFE_HOME")
        or os.path.expanduser("~/.tokensafe")
    )
    try:
        root = os.path.realpath(workspace)
    except OSError as exc:
        probe["error"] = f"workspace is not resolvable: {exc}"
        return probe
    probe["root"] = root
    digest = hashlib.sha256(root.encode("utf-8")).hexdigest()[:16]
    path = os.path.join(home, "runtimes", f"{digest}.json")
    probe["path"] = path
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except FileNotFoundError:
        return probe
    except OSError as exc:
        probe["exists"] = True
        probe["error"] = str(exc)
        return probe
    probe["exists"] = True
    try:
        probe["mode"] = os.stat(path).st_mode & 0o777
        probe["json"] = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError) as exc:
        probe["error"] = f"corrupt registry JSON: {exc}"
    return probe


def _descriptor_has(entry: Any, dotted: str) -> bool:
    node = entry
    for segment in dotted.split("."):
        if not isinstance(node, dict) or segment not in node:
            return False
        node = node[segment]
    return True


def _descriptor_evaluate(
    case: Dict[str, Any], probe: Dict[str, Any], profile: str, base_url: str
) -> str:
    if probe.get("error"):
        return f"descriptor {probe.get('path') or '(unresolved)'} is unreadable: {probe['error']}"
    if not probe.get("exists") or not isinstance(probe.get("json"), dict):
        return f"descriptor {probe.get('path')} was not written"
    registry = probe["json"]
    entry = registry.get(profile)
    if not isinstance(entry, dict):
        return f"descriptor has no {profile} entry (spec §9.2)"
    spec = case.get("expectDescriptor") or {}
    for field_name in spec.get("fields") or []:
        if not _descriptor_has(entry, field_name):
            return f"{profile} entry missing expected field {field_name!r}"
    if spec.get("urlMatchesTransport"):
        url = entry.get("url")
        if not isinstance(url, str) or not url:
            return f"{profile} entry has no url"
        if base_url and _normalize_endpoint(url) != _normalize_endpoint(base_url):
            return f"descriptor url {url!r} does not match the certified endpoint {base_url!r}"
    if spec.get("workspaceRootMatches"):
        if registry.get("workspaceRoot") != probe.get("root"):
            return (
                f"workspaceRoot {registry.get('workspaceRoot')!r} is not the canonical "
                f"workspace {probe.get('root')!r}"
            )
    mode = spec.get("mode")
    if mode:
        want = int(str(mode), 8)
        if probe.get("mode") != want:
            return f"descriptor mode must be {mode}, got 0o{probe.get('mode') or 0:o}"
    preserved = spec.get("preservesProfile")
    if preserved and not isinstance(registry.get(preserved), dict):
        return f"writer did not preserve the {preserved} entry (read-modify-write)"
    return ""


def _raw_wire_request(url: str, headers: Dict[str, str], payload: bytes) -> Dict[str, Any]:
    """Sends a raw request so an early 413 stays readable.

    An oversized body is refused from its Content-Length before the server drains
    it; urllib then raises EPIPE while still writing and loses the response. A raw
    socket lets us stop writing and read the verdict anyway.
    """
    import socket as socket_module
    from urllib.parse import urlparse

    parsed = urlparse(url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 80
    path = parsed.path or "/"
    lines = [f"POST {path} HTTP/1.1", f"Host: {host}:{port}", "Connection: close", "Expect: 100-continue"]
    lines.extend(f"{key}: {value}" for key, value in headers.items())
    lines.append(f"Content-Length: {len(payload)}")
    head = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
    try:
        with socket_module.create_connection((host, port), timeout=30) as sock:
            sock.sendall(head)
            # Give the server the chance to refuse from Content-Length before the
            # body is written; only send it after 100 Continue (or if the server
            # ignores the expectation and waits).
            sock.settimeout(5)
            received = b""
            try:
                while b"\r\n\r\n" not in received:
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    received += chunk
            except socket_module.timeout:
                pass
            head_bytes, _, pending = received.partition(b"\r\n\r\n")
            if head_bytes.startswith(b"HTTP/1.1 100") or head_bytes.startswith(b"HTTP/1.0 100"):
                try:
                    sock.sendall(payload)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                head_bytes = b""
            elif not head_bytes:
                try:
                    sock.sendall(payload)
                except (BrokenPipeError, ConnectionResetError):
                    pass
            sock.settimeout(30)
            data = head_bytes
            if pending:
                data += b"\r\n\r\n" + pending
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                data += chunk
    except OSError as exc:
        return {"error": f"transport error: {exc}"}
    head_bytes, _, body = data.partition(b"\r\n\r\n")
    status_line = head_bytes.split(b"\r\n", 1)[0].decode("latin-1", "replace")
    parts = status_line.split()
    status = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    text = body.decode("utf-8", "replace").strip()
    parsed_body: Any = None
    if text:
        try:
            parsed_body = json.loads(text)
        except ValueError:
            return {"status": status, "text": text, "error": f"response is not JSON: {text[:80]}"}
    return {"status": status, "text": text, "parsed": parsed_body}


def _wire_request(case: Dict[str, Any], wire: Dict[str, Any]) -> Dict[str, Any]:
    """Sends one raw frame; returns {status, text, parsed, error}."""
    payload = str(case.get("rawBody") or "")
    size = int(case.get("rawBodyBytes") or 0)
    if size > 0:
        payload = "x" * size
    headers = {"Content-Type": "application/json"}
    headers.update({str(k): str(v) for k, v in (case.get("headers") or {}).items()})
    if wire.get("token"):
        headers["X-OUMV-Session-Token"] = str(wire["token"])
    if size > 0:
        return _raw_wire_request(str(wire["url"]), headers, payload.encode("utf-8"))
    request = urlrequest.Request(
        str(wire["url"]), data=payload.encode("utf-8"), headers=headers, method="POST"
    )
    try:
        with urlrequest.urlopen(request, timeout=30) as response:
            status = response.status
            body = response.read()
    except HTTPError as exc:
        status = exc.code
        body = exc.read()
    except URLError as exc:
        return {"error": f"transport error: {exc}"}
    text = body.decode("utf-8", "replace").strip()
    parsed: Any = None
    if text:
        try:
            parsed = json.loads(text)
        except ValueError as exc:
            return {"status": status, "text": text, "error": f"response is not JSON: {exc}"}
    return {"status": status, "text": text, "parsed": parsed}


async def _run_wire_case(
    case: Dict[str, Any],
    wire: Dict[str, Any],
    protocol_version: str,
    post: Callable[[str, Dict[str, Any]], Awaitable[Dict[str, Any]]],
    markers: Markers,
) -> str:
    probe = await asyncio.to_thread(_wire_request, case, wire)
    if probe.get("error"):
        return str(probe["error"])
    if case.get("expectHttpStatus") is not None and probe.get("status") != case["expectHttpStatus"]:
        return f"expected HTTP {case['expectHttpStatus']}, got {probe.get('status')}"
    text = str(probe.get("text") or "")
    parsed = probe.get("parsed")
    if case.get("expectNoResponse") and text:
        return f"expected no response frame, got {text[:200]}"
    if case.get("expectNullId"):
        if not isinstance(parsed, dict):
            return f"expected a response echoing id=null, got {text[:200]}"
        if parsed.get("id") is not None:
            return f"expected a response echoing id=null, got id {parsed.get('id')!r}"
        if parsed.get("error"):
            return f"expected a result for id=null, got error {parsed['error']}"
    batch_result_ids = case.get("expectBatchResultIds") or []
    batch_errors = case.get("expectBatchErrors") or {}
    if batch_result_ids or batch_errors:
        if not isinstance(parsed, list):
            return f"expected a batch response array, got {text[:200]}"
        wanted = len(batch_result_ids) + len(batch_errors)
        if len(parsed) != wanted:
            return (
                f"batch must answer exactly {wanted} entries (notifications get none), "
                f"got {len(parsed)}"
            )
        by_id = {
            str(entry.get("id")): entry
            for entry in parsed
            if isinstance(entry, dict) and entry.get("id") is not None
        }
        for raw_id in batch_result_ids:
            entry = by_id.get(str(raw_id))
            if entry is None:
                return f"batch response is missing id {raw_id!r}"
            if entry.get("error"):
                return f"batch entry {raw_id!r} answered error {entry['error']}"
        for raw_id, code in batch_errors.items():
            entry = by_id.get(str(raw_id))
            if entry is None:
                return f"batch response is missing id {raw_id!r}"
            if (entry.get("error") or {}).get("code") != code:
                return f"batch entry {raw_id!r} must answer error {code}"
    if case.get("expectError"):
        if isinstance(parsed, list):
            return "expected a single error response, got a batch array"
        single = parsed if isinstance(parsed, dict) else {"jsonrpc": "2.0", "id": None}
        message = _check(
            {"id": case["id"], "level": case["level"], "expectError": case["expectError"]},
            single,
            markers,
        )
        if message:
            return message
    if case.get("expectAlive"):
        alive = await post("oumv/handshake", {"protocolVersion": protocol_version})
        if alive.get("error"):
            return f"runtime did not stay alive after the probe: {alive['error']}"
    return ""


FAMILIES = (
    "cases",
    "pushCases",
    "capabilityCases",
    "authCases",
    "absenceCases",
    "discoveryCases",
    "wireCases",
    "policyCases",
    "browserCases",
    "sessionCases",
)


def _family_coverage(
    spec: Dict[str, Any],
    results: List[Dict[str, Any]],
    *,
    transport: str,
    capabilities: Dict[str, Any],
    policy: bool,
    discovery: Optional[Dict[str, Any]],
    wire: Optional[Dict[str, Any]],
) -> tuple[Dict[str, str], List[Dict[str, str]]]:
    """Records why a fixture family produced no case (spec §10.3, revision v1.20).

    ``n/a`` means the family does not apply to this run; ``notRun`` means it was
    applicable but never executed, and carries the reason. A report with a
    ``notRun`` entry is incomplete and must not satisfy a claim gate.
    """
    owners: Dict[str, str] = {}
    for family in FAMILIES:
        for case in spec.get(family) or []:
            case_id = case.get("id")
            if isinstance(case_id, str):
                owners[case_id] = family

    ran = {owners[result["id"]] for result in results if result.get("id") in owners}
    coverage: Dict[str, str] = {}
    not_run: List[Dict[str, str]] = []
    for family in FAMILIES:
        if not spec.get(family):
            continue
        if family in ran:
            coverage[family] = "ran"
            continue
        reason = _not_run_reason(
            family,
            transport=transport,
            capabilities=capabilities,
            policy=policy,
            discovery=discovery,
            wire=wire,
        )
        if reason:
            coverage[family] = "notRun"
            not_run.append({"family": family, "reason": reason})
        else:
            coverage[family] = "n/a"
    return coverage, not_run


def _not_run_reason(
    family: str,
    *,
    transport: str,
    capabilities: Dict[str, Any],
    policy: bool,
    discovery: Optional[Dict[str, Any]],
    wire: Optional[Dict[str, Any]],
) -> Optional[str]:
    if family == "cases":
        return "the ordered case family produced no result"
    if family in ("capabilityCases", "sessionCases", "absenceCases"):
        return None if capabilities else "the runner had no handshake capabilities"
    if family == "discoveryCases":
        if transport == "stdio":
            return None
        return None if discovery else "no discovery probe was supplied"
    if family == "wireCases":
        if transport != "http":
            return None
        return None if wire else "no HTTP wire probe was supplied"
    if family == "policyCases":
        if policy and not capabilities:
            return "policy cases need handshake capabilities"
        return None
    return None


async def run_conformance(
    post: Callable[[str, Dict[str, Any]], Awaitable[Dict[str, Any]]],
    spec_path: str | Path,
    markers: Markers,
    adapter_name: str = "tokensafe-python",
    framework: str = "fastapi",
    *,
    policy: bool = False,
    profile: Optional[str] = None,
    discovery: Optional[Dict[str, Any]] = None,
    wire: Optional[Dict[str, Any]] = None,
    transport: str = "http",
    timeout_cases: bool = False,
) -> Dict[str, Any]:
    """Runs every fixture case through ``post`` and returns a certification report.

    ``post(method, params)`` must return the decoded JSON-RPC response envelope.
    """
    spec = load_cases(spec_path)
    results: List[Dict[str, Any]] = []

    handshake_result: Dict[str, Any] = {}
    handshake = await post("oumv/handshake", {})
    if not handshake.get("error"):
        handshake_result = handshake.get("result") or {}
    negotiated_version = str(handshake_result.get("protocolVersion") or "")

    async def refresh_workspace_version() -> None:
        # Earlier cases legitimately mutate the workspace, so the §4.1 token is
        # captured just in time, right before the case that references it.
        if not _wire_at_least(negotiated_version, "1.6.0"):
            return
        probe = await post("oumv/observe", {"level": "L0"})
        if not probe.get("error"):
            markers.workspace_version = str((probe.get("result") or {}).get("workspaceVersion") or "")

    # Capabilities are read once, before any case runs: since revision v1.11 an
    # ordered case may carry requiresCapability too (a read-only runtime, §8.5,
    # has no mutating methods, so those cases are not part of its report).
    capabilities: Dict[str, Any] = handshake_result.get("capabilities") or {}

    # Wire 1.11.0: a runtime that meters calls requires the handshake session on
    # every request. The wrapper carries the suite session; a request naming its own
    # sessionId (the session family) keeps it, and the omitSession probe bypasses it.
    raw_post = post
    suite_session_id = str(handshake_result.get("sessionId") or "")

    async def _session_post(method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        if (
            suite_session_id
            and method not in ("oumv/handshake", "oumv/disconnect")
            and "sessionId" not in params
        ):
            params = {**params, "sessionId": suite_session_id}
        return await raw_post(method, params)

    post = _session_post

    for case in spec["cases"]:
        # stdio is a single stream with one reader; concurrent requests cannot be
        # framed there, so the parallel OCC case runs only on HTTP/WS transports.
        if isinstance(case.get("parallel"), dict) and transport == "stdio":
            continue
        minimum = str(case.get("minWireVersion") or "")
        if minimum and not _wire_at_least(negotiated_version, minimum):
            continue
        if (case.get("requiresCapability")
                and not _capability_enabled(capabilities, str(case["requiresCapability"]))):
            continue
        if _references_workspace_version(case.get("params") or {}):
            await refresh_workspace_version()
        outcome = {"id": case["id"], "level": case["level"], "status": "passed", "error": ""}

        for precondition in case.get("preconditions", []):
            if precondition != "verify":
                outcome["status"] = "failed"
                outcome["error"] = f"unknown precondition {precondition!r}"
                break
            body = await post(
                "oumv/verify",
                markers.substitute({"target": markers.verify_target, "action": "conformance-probe"}),
            )
            if body.get("error"):
                outcome["status"] = "failed"
                outcome["error"] = f"verify precondition failed: {body['error']}"
                break
        if outcome["status"] == "passed":
            parallel = case.get("parallel")
            if isinstance(parallel, dict):
                # Revision v1.27: concurrent identical mutations; one winner.
                count = int(parallel.get("count") or 0)
                wanted = int(parallel.get("successes") or 0)
                code = parallel.get("errorCode")
                responses = await asyncio.gather(*[
                    post(case["method"], markers.substitute(case.get("params", {})))
                    for _ in range(count)
                ])
                passed = sum(1 for body in responses if not body.get("error"))
                refused = sum(1 for body in responses if (body.get("error") or {}).get("code") == code)
                if passed != wanted or refused != count - wanted:
                    outcome["status"] = "failed"
                    outcome["error"] = (
                        f"parallel {count}x: expected {wanted} success and {count - wanted} error {code}, "
                        f"got {passed} success and {refused} expected errors"
                    )
            elif case.get("idempotencyReplay"):
                first = await post(case["method"], markers.substitute(case.get("params", {})))
                second = await post(case["method"], markers.substitute(case.get("params", {})))
                if first.get("error"):
                    outcome["status"] = "failed"
                    outcome["error"] = "idempotency first call failed"
                elif second.get("error"):
                    outcome["status"] = "failed"
                    outcome["error"] = "idempotency replay failed"
                elif first.get("result") != second.get("result"):
                    outcome["status"] = "failed"
                    outcome["error"] = "idempotency replay returned a different result instead of the cached one"
            else:
                body = await post(case["method"], markers.substitute(case.get("params", {})))
                message = _check(case, body, markers)
                if message:
                    outcome["status"] = "failed"
                    outcome["error"] = message
        results.append(outcome)

    # Opt-in timeout family: only a certifier that asks exercises a slow build.
    if timeout_cases:
        for case in spec.get("timeoutCases") or []:
            if (case.get("requiresCapability")
                    and not _capability_enabled(capabilities, str(case["requiresCapability"]))):
                continue
            outcome = {"id": case["id"], "level": case["level"], "status": "passed", "error": ""}
            body = await post(case["method"], markers.substitute(case.get("params", {})))
            message = _check(case, body, markers)
            if message:
                outcome["status"] = "failed"
                outcome["error"] = message
            results.append(outcome)

    # Capability cases prove an advertised claim; a runtime that does not make the
    # claim is not penalised, the case simply is not part of its report.
    if spec.get("capabilityCases"):
        for case in spec["capabilityCases"]:
            if not _capability_enabled(capabilities, str(case.get("requiresCapability") or "")):
                continue
            if policy and str(case.get("requiresCapability") or "") == "observeQuery.readOnly":
                # A policy-off target has the query permission switched off; the
                # query capability cases need exactly that permission.
                continue
            outcome = {"id": case["id"], "level": case["level"], "status": "passed", "error": ""}
            await _cleanup_paths(post, case.get("cleanup"), markers)
            body = await post(case["method"], markers.substitute(case.get("params", {})))
            message = _check(case, body, markers)
            follow_up = case.get("followUp")
            if not message and follow_up:
                follow_body = await post(follow_up["method"], markers.substitute(follow_up.get("params", {})))
                follow_message = _check(follow_up, follow_body, markers)
                if follow_message:
                    message = f"follow-up: {follow_message}"
            if message:
                outcome["status"] = "failed"
                outcome["error"] = message
            results.append(outcome)

    # Absence cases prove the negative contract of §4.5: a parameter whose
    # capability is not advertised is refused with -32006, never silently run.
    for case in spec.get("absenceCases") or []:
        if _capability_enabled(capabilities, str(case.get("absentCapability") or "")):
            continue
        if _capability_enabled(capabilities, "readOnly"):
            continue
        profiles = case.get("profiles") or []
        if profiles and (not profile or profile not in profiles):
            continue
        outcome = {"id": case["id"], "level": case["level"], "status": "passed", "error": ""}
        body = await post(case["method"], markers.substitute(case.get("params", {})))
        message = _check(case, body, markers)
        if message:
            outcome["status"], outcome["error"] = "failed", message
        results.append(outcome)

    # Discovery cases assert the workspace registry the runtime wrote at boot.
    # The artifact is a host file, so the certifier supplies the workspace.
    if discovery:
        probe = _descriptor_probe(discovery)
        for case in spec.get("discoveryCases") or []:
            case_profile = case.get("profile")
            target_profile = case_profile or profile
            if not target_profile:
                continue
            if case_profile and profile and case_profile != profile:
                continue
            outcome = {"id": case["id"], "level": case["level"], "status": "passed", "error": ""}
            message = _descriptor_evaluate(
                case, probe, str(target_profile), str(discovery.get("base_url") or "")
            )
            if message:
                outcome["status"], outcome["error"] = "failed", message
            results.append(outcome)

    # Wire cases carry raw frames the ordinary request model cannot express.
    if wire:
        for case in spec.get("wireCases") or []:
            if "http" not in (case.get("transports") or []):
                continue
            outcome = {"id": case["id"], "level": case["level"], "status": "passed", "error": ""}
            message = await _run_wire_case(
                case, wire, spec.get("protocolVersion", SPEC_VERSION), post, markers
            )
            if message:
                outcome["status"], outcome["error"] = "failed", message
            results.append(outcome)

    # Policy cases prove the §14.2 refusal: the method is registered (the capability
    # is still advertised) and answers -32007 with the registry reason.
    if policy:
        for case in spec.get("policyCases") or []:
            if not _capability_enabled(capabilities, str(case.get("requiresCapability") or "")):
                continue
            outcome = {"id": case["id"], "level": case["level"], "status": "passed", "error": ""}
            body = await post(case["method"], markers.substitute(case.get("params", {})))
            message = _check(case, body, markers)
            if message:
                outcome["status"] = "failed"
                outcome["error"] = message
            results.append(outcome)

    # Session cases prove the advertised TTL: a session issued with a short
    # lifetime must be dead after it (-32011, data.reason=session_expired).
    for case in spec.get("sessionCases") or []:
        if not _capability_enabled(capabilities, str(case.get("requiresCapability") or "")):
            continue
        outcome = {"id": case["id"], "level": case["level"], "status": "passed", "error": ""}
        # Wire 1.11.0: the runtime must refuse a metered call without a sessionId.
        if case.get("omitSession"):
            body = await raw_post(case["method"], markers.substitute(case.get("params", {})))
            message = _check(case, body, markers)
            if message:
                outcome["status"], outcome["error"] = "failed", message
            results.append(outcome)
            continue
        if case.get("rateLimitRequests"):
            outcome = await _run_rate_limit_case(case, post, spec, markers)
            results.append(outcome)
            continue
        handshake_params: Dict[str, Any] = {
            "protocolVersion": spec.get("protocolVersion", SPEC_VERSION)
        }
        ttl_seconds = case.get("ttlSeconds")
        if ttl_seconds:
            handshake_params["sessionTtlSeconds"] = ttl_seconds
        handshake = await post("oumv/handshake", handshake_params)
        result = handshake.get("result") or {}
        granted = result.get("ttlSeconds")
        session_id = result.get("sessionId")
        if handshake.get("error"):
            outcome["status"], outcome["error"] = "failed", f"handshake with session params failed: {handshake['error']}"
        elif not isinstance(session_id, str) or not session_id:
            outcome["status"], outcome["error"] = "failed", "handshake returned no sessionId"
        elif case.get("disconnect"):
            closed = await post("oumv/disconnect", {"sessionId": session_id})
            if closed.get("error"):
                outcome["status"], outcome["error"] = "failed", f"oumv/disconnect failed: {closed['error']}"
            else:
                params = markers.substitute(case.get("params", {}))
                params["sessionId"] = session_id
                body = await post(case["method"], params)
                message = _check(case, body, markers)
                if message:
                    outcome["status"], outcome["error"] = "failed", message
        elif not isinstance(granted, int) or granted > ttl_seconds:
            outcome["status"], outcome["error"] = (
                "failed",
                f"runtime granted ttlSeconds={granted!r}, expected <= {ttl_seconds}",
            )
        else:
            await asyncio.sleep(granted + 0.3)
            params = markers.substitute(case.get("params", {}))
            params["sessionId"] = session_id
            body = await post(case["method"], params)
            message = _check(case, body, markers)
            if message:
                outcome["status"], outcome["error"] = "failed", message
        results.append(outcome)

    passed = sum(1 for r in results if r["status"] == "passed")
    skipped = sum(1 for r in results if r["status"] == "skipped")
    coverage, not_run = _family_coverage(
        spec,
        results,
        transport=transport,
        capabilities=capabilities,
        policy=policy,
        discovery=discovery,
        wire=wire,
    )
    return {
        "adapterName": adapter_name,
        "framework": framework,
        "specVersion": spec.get("protocolVersion", SPEC_VERSION),
        "fixtureVersion": spec.get("fixtureVersion", 1),
        "total": len(results),
        "passed": passed,
        "failed": len(results) - passed - skipped,
        "skipped": skipped,
        "familyCoverage": coverage,
        "notRun": not_run,
        "attainedLevel": attained_level(results),
        "levels": summarize_levels(results),
        "cases": results,
        "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def save_report(report: Dict[str, Any], path: str | Path) -> Path:
    """Writes the report as pretty JSON, creating parent directories."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return target

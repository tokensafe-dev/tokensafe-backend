#!/usr/bin/env python3
"""Chaos: SIGKILL a runtime in the middle of applyEdit and prove the file is sane.

The invariant is deliberately binary: after the kill the target is exactly the old
bytes or exactly the new bytes — never a truncation and never a mix. The runtime is
started from a caller-supplied command (one per adapter), so the harness is the
same for Go, Node, Python, Java, PHP and .NET.

    python3 chaos/kill_mid_edit.py \
      --start-cmd './chaos/certserver -addr 127.0.0.1:{port} -workspace {workspace}' \
      --workspace /tmp/ws --target chaos_target.go \
      --append-line '// chaos' --report chaos/go.json
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

HEADERS = {"Content-Type": "application/json"}


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def rpc(url: str, method: str, params: dict, timeout: float = 30.0) -> dict:
    body = json.dumps({"jsonrpc": "2.0", "id": method, "method": method, "params": params}).encode()
    request = urllib.request.Request(url, data=body, headers=HEADERS, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {"error": {"message": f"transport: {exc}"}}


def wait_ready(url: str, deadline: float) -> str:
    while time.time() < deadline:
        reply = rpc(url, "oumv/handshake", {"protocolVersion": "1.9.0"}, timeout=1.0)
        session = ((reply.get("result") or {}).get("sessionId")) if not reply.get("error") else None
        if session:
            return str(session)
        time.sleep(0.1)
    raise RuntimeError("runtime did not answer a handshake within the deadline")


def start(cmd: str, workspace: str, port: int, env: dict) -> subprocess.Popen:
    rendered = cmd.replace("{workspace}", workspace).replace("{port}", str(port))
    return subprocess.Popen(
        shlex.split(rendered),
        cwd=workspace,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def kill_tree(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        process.kill()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def backup_present(workspace: str) -> bool:
    candidates = [
        os.path.join(workspace, ".tokensafe", "backups"),
        os.path.join(workspace, ".oumv", "backups"),
    ]
    for directory in candidates:
        if os.path.isdir(directory) and any(os.scandir(directory)):
            return True
    return False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start-cmd", required=True, help="command with {workspace} and {port}")
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--target", required=True, help="workspace-relative file to edit")
    parser.add_argument("--append-line", default="// chaos", help="valid comment appended to the file")
    parser.add_argument("--attempts", type=int, default=3)
    parser.add_argument("--kill-delay-ms", type=float, default=2.0)
    parser.add_argument("--report", default="")
    parser.add_argument("--repo-root", default="", help="prefix rewritten to $REPO in the report")
    args = parser.parse_args()

    roots = []
    if args.repo_root:
        roots.append((os.path.abspath(args.repo_root), "$REPO"))
    roots.append((os.path.expanduser("~"), "$HOME"))
    roots.sort(key=lambda item: len(item[0]), reverse=True)

    def scrub(text: str) -> str:
        for absolute, placeholder in roots:
            text = text.replace(absolute, placeholder)
        return text

    workspace = os.path.abspath(args.workspace)
    target = os.path.join(workspace, args.target)
    if not os.path.isfile(target):
        raise SystemExit(f"target does not exist: {target}")

    original = open(target, "rb").read()
    appended = (args.append_line + "\n").encode("utf-8")
    expected_new = original + appended
    attempts = []
    torn = False

    env = dict(os.environ)
    env["TOKENSAFE_CERT_WORKSPACE"] = workspace

    for attempt in range(1, args.attempts + 1):
        # Reset to the original bytes between attempts and let the runtime re-read.
        with open(target, "wb") as handle:
            handle.write(original)
        port = free_port()
        url = f"http://127.0.0.1:{port}/__oumv/rpc"
        process = start(args.start_cmd, workspace, port, env)
        try:
            session = wait_ready(url, time.time() + 20)
            before = rpc(url, "oumv/getSource", {"path": args.target, "sessionId": session})
            version = ((before.get("result") or {}).get("version")) if not before.get("error") else None
            if not version:
                raise RuntimeError(f"getSource did not return a version: {before}")

            request = {
                "path": args.target,
                "replacement": (original + appended).decode("utf-8"),
                "expectedVersion": version,
                "sessionId": session,
            }
            error_box: list[str] = []

            def edit() -> None:
                reply = rpc(url, "oumv/applyEdit", request, timeout=60)
                if reply.get("error"):
                    error_box.append(str(reply["error"].get("message")))

            thread = threading.Thread(target=edit, daemon=True)
            thread.start()
            time.sleep(max(0.0, args.kill_delay_ms) / 1000.0)
            kill_tree(process)
            thread.join(timeout=5)

            after = open(target, "rb").read()
            state = "old" if after == original else "new" if after == expected_new else "torn"
            torn = torn or state == "torn"
            attempts.append({
                "attempt": attempt,
                "bytes": len(after),
                "state": state,
                "backupPresent": backup_present(workspace),
                "editError": error_box[0] if error_box else "",
            })
        except Exception as exc:  # noqa: BLE001 - the report carries the reason
            attempts.append({"attempt": attempt, "state": "error", "error": scrub(str(exc))})
            torn = True
        finally:
            kill_tree(process)

    report = {"adapter": scrub(args.start_cmd), "target": args.target, "torn": torn, "attempts": attempts}
    if args.report:
        os.makedirs(os.path.dirname(os.path.abspath(args.report)), exist_ok=True)
        with open(args.report, "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2)
            handle.write("\n")
    print(json.dumps(report))
    return 1 if torn else 0


if __name__ == "__main__":
    raise SystemExit(main())

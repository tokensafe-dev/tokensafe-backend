#!/usr/bin/env bash
#
# §9.2 discovery registry helpers for the Python certification scripts.
#
# A backend certificate must prove that the runtime wrote the per-workspace
# registry, preserved the other profile's entry and removed only its own entry on
# shutdown. The conformance `discoveryCases` family reads that file, so the script
# seeds a `frontend` entry before the server starts and checks the cleanup after
# it stops. The registry home is a throw-away directory: a certification run must
# never touch the developer's real ~/.tokensafe.
#
# Source after $OUMV and $WORKSPACE conventions are set:
#   . "$HERE/cert_descriptor.sh"
#   seed_descriptor            # after prepare_workspace, before start_server
#   check_descriptor_cleanup   # after stop_server, before rm -rf "$WORKSPACE"

SEED_DESCRIPTOR="$OUMV/scripts/seed-descriptor.mjs"
export TOKENSAFE_HOME="${TOKENSAFE_CERT_HOME:-$(mktemp -d "${TMPDIR:-/tmp}/oumv-descriptor-home.XXXXXX")}"
export OUMV_SEEDED_HOME="$TOKENSAFE_HOME"

seed_descriptor() {
  if [ ! -f "$SEED_DESCRIPTOR" ]; then
    echo "✗ descriptor helper not found: $SEED_DESCRIPTOR" >&2
    return 1
  fi
  node "$SEED_DESCRIPTOR" --workspace "$WORKSPACE" --profile frontend --home "$TOKENSAFE_HOME" >/dev/null
}

check_descriptor_cleanup() {
  if [ ! -f "$SEED_DESCRIPTOR" ]; then
    return 0
  fi
  node "$SEED_DESCRIPTOR" --workspace "$WORKSPACE" --profile frontend --home "$TOKENSAFE_HOME" --check-cleanup >/dev/null
}

# Proves the §4.5 sandbox is control, not observation: the probe route writes
# through the transaction the hook owns, so after the rollback the row must still
# hold its original value. A "verified" report with a changed row is a lie.
check_sandbox_row() {
  local db_path="$1"
  "$PYTHON" - "$db_path" <<'PY'
import sqlite3
import sys

path = sys.argv[1]
with sqlite3.connect(path) as conn:
    row = conn.execute("SELECT v FROM cert_probe WHERE id = 1").fetchone()
if row is None:
    raise SystemExit(f"✗ sandbox probe row missing in {path}")
if row[0] != 0:
    raise SystemExit(f"✗ sandbox probe row is {row[0]} in {path}: the transaction was not rolled back")
print(f"✓ sandbox probe row unchanged in {path}")
PY
}

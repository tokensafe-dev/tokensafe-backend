#!/usr/bin/env bash
# Revision v1.29: exercise the opt-in timeout family and the slow allowlisted build.
export TOKENSAFE_CONFORMANCE_TIMEOUT_CASES=1
export TOKENSAFE_OUMV_BUILD_ALLOWLIST="${TOKENSAFE_OUMV_BUILD_ALLOWLIST:-sleep 2}"

#
# Produces the Django certificates: serves cert_app_django with werkzeug (a real
# Django project mounting the adapter through mount_tokensafe), points
# oumv-certify at the WSGI binding and writes the reports.
#
#   ./certify-django.sh
#   REPORT_DIR=/tmp/certs ./certify-django.sh
#
# Writes:
#   <REPORT_DIR>/python-django.json           request/response suite (HTTP)
#   <REPORT_DIR>/python-django-readonly.json  §8.5 read-only deployment
#   <REPORT_DIR>/python-django-query-disabled.json  §14.2 workspace policy
#
# Django is WSGI here: the binding serves HTTP only, so no SSE/WS certificate
# is produced and the manifest advertises the http transport alone.
#
# Environment:
#   OUMV_REPO   agent-oumv checkout (default: ../../agent-oumv)
#   REPORT_DIR  report directory (default: <repo>/certification)
#   PY_PORT     listen port (default: 18094)
#   PYTHON      interpreter with django/sqlalchemy (default: python/.venv/bin/python)
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
PROJECTS="$(cd "$REPO/.." && pwd)"
OUMV="${OUMV_REPO:-$PROJECTS/agent-oumv}"
REPORT_DIR="${REPORT_DIR:-$REPO/certification}"
MARKERS="$HERE/cert_markers.json"
CERTIFY="$OUMV/packages/conformance/dist/cli/certify.js"
FIXTURES="$OUMV/fixtures/conformance-cases.json"
PORT="${PY_PORT:-18094}"
CERT_TOKEN="${OUMV_CERT_TOKEN:-oumv-cert-token}"
PYTHON="${PYTHON:-$HERE/.venv/bin/python}"
[ -x "$PYTHON" ] || PYTHON="$(command -v python3 || true)"

[ -f "$CERTIFY" ] || { echo "oumv-certify not built: $CERTIFY (set OUMV_REPO and build @oumv/conformance)" >&2; exit 2; }
[ -f "$FIXTURES" ] || { echo "fixtures not found: $FIXTURES" >&2; exit 2; }
[ -f "$MARKERS" ] || { echo "markers not found: $MARKERS" >&2; exit 2; }
[ -n "$PYTHON" ] || { echo "python interpreter not found; set PYTHON" >&2; exit 2; }
command -v node >/dev/null 2>&1 || { echo "node is required for oumv-certify" >&2; exit 2; }

# §9.2: the discovery family reads the registry file this run writes.
. "$HERE/cert_descriptor.sh"

mkdir -p "$REPORT_DIR"
WORKSPACE=""
SERVER_PID=""

stop_server() {
  if [ -n "$SERVER_PID" ] && kill -0 "$SERVER_PID" 2>/dev/null; then
    # SIGTERM: cert_serve_django turns it into a normal exit, so the adapter's
    # atexit descriptor removal runs.
    kill -TERM "$SERVER_PID" 2>/dev/null || true
    wait "$SERVER_PID" 2>/dev/null || true
  fi
  SERVER_PID=""
}

cleanup() {
  stop_server
  if [ -n "$WORKSPACE" ]; then
    if [ "${CERT_DEBUG:-0}" = "1" ]; then
      echo "debug: workspace kept at $WORKSPACE"
    else
      rm -rf "$WORKSPACE"
    fi
  fi
  return 0
}
trap cleanup EXIT

prepare_workspace() {
  WORKSPACE="$(mktemp -d "${TMPDIR:-/tmp}/oumv-django-cert.XXXXXX")"
  printf 'SECRET\n' > "$(dirname "$WORKSPACE")/oumv_conformance_outside.txt"
  ln -sfn ../oumv_conformance_outside.txt "$WORKSPACE/__oumv_conformance_symlink.txt"
  printf 'value = 0\n' > "$WORKSPACE/conformance_fixture.py"
  printf 'value = 41\n' > "$WORKSPACE/conformance_edit_target.py"
  printf 'def value():\n    return 41\n' > "$WORKSPACE/conformance_symbol_target.py"
  printf 'value = 1\n' > "$WORKSPACE/conformance_delete_target.py"
  printf 'value = 2\n' > "$WORKSPACE/conformance_rename_source.py"
}

start_server() {
  local read_only="${1:-0}"
  local query_disabled="${2:-0}"
  if node -e "const s=require('net').connect($PORT,'127.0.0.1');s.on('connect',()=>process.exit(0));s.on('error',()=>process.exit(1))" >/dev/null 2>&1; then
    echo "✗ port $PORT is already in use; kill the stale server first" >&2
    return 1
  fi
  seed_descriptor
  export TOKENSAFE_CERT_DB_DIR="$(dirname "$WORKSPACE")/$(basename "$WORKSPACE").db"
  mkdir -p "$TOKENSAFE_CERT_DB_DIR"
  # The log lives OUTSIDE the workspace: werkzeug appends a line per request, and a
  # file inside the workspace would change the §4.1 digest on every call, turning a
  # matching ifVersion into a false -32010 (the .NET harness hit the same trap).
  SERVER_LOG="$(dirname "$WORKSPACE")/$(basename "$WORKSPACE").django-werkzeug.log"
  ( export TOKENSAFE_CERT_WORKSPACE="$WORKSPACE" TOKENSAFE_OUMV_AUTH_TOKEN="$CERT_TOKEN" \
      TOKENSAFE_CERT_READ_ONLY="$read_only" TOKENSAFE_CERT_QUERY_DISABLED="$query_disabled" \
      TOKENSAFE_CERT_PORT="$PORT"; cd "$HERE"; \
    exec "$PYTHON" cert_serve_django.py ) >"$SERVER_LOG" 2>&1 &
  SERVER_PID=$!
  for _ in $(seq 1 120); do
    if node -e "const s=require('net').connect($PORT,'127.0.0.1');s.on('connect',()=>process.exit(0));s.on('error',()=>process.exit(1))" >/dev/null 2>&1; then
      return 0
    fi
    sleep 0.5
  done
  echo "✗ the Django server did not start; log:" >&2
  tail -30 "$SERVER_LOG" >&2
  return 1
}

reset_workspace() {
  stop_server
  check_descriptor_cleanup
  if [ -n "${TOKENSAFE_CERT_DB_DIR:-}" ]; then rm -rf "$TOKENSAFE_CERT_DB_DIR"; unset TOKENSAFE_CERT_DB_DIR; fi
  if [ -n "$WORKSPACE" ]; then rm -rf "$WORKSPACE"; fi
  WORKSPACE=""
}

echo "▸ certifying Flask request/response suite (WSGI/HTTP)"
prepare_workspace
start_server 0
node "$CERTIFY" --adapter python-django --framework django --profile backend \
  --url "http://127.0.0.1:$PORT/__oumv/rpc" --token "$CERT_TOKEN" \
  --discovery-workspace "$WORKSPACE" --discovery-home "$TOKENSAFE_HOME" \
  --markers "@$MARKERS" --fixtures "$FIXTURES" \
  --report "$REPORT_DIR/python-django.json" --min-level 3
check_sandbox_row "$TOKENSAFE_CERT_DB_DIR/cert.sqlite"
reset_workspace

echo "▸ certifying Flask read-only deployment (§8.5)"
prepare_workspace
start_server 1
node "$CERTIFY" --adapter python-django --framework django --profile backend \
  --url "http://127.0.0.1:$PORT/__oumv/rpc" --token "$CERT_TOKEN" \
  --discovery-workspace "$WORKSPACE" --discovery-home "$TOKENSAFE_HOME" \
  --markers "@$MARKERS" --fixtures "$FIXTURES" \
  --report "$REPORT_DIR/python-django-readonly.json" --min-level 1
reset_workspace

echo "▸ certifying the §14.2 workspace policy (permissions.query=false)"
prepare_workspace
start_server 0 1
node "$CERTIFY" --adapter python-django --framework django --profile backend \
  --url "http://127.0.0.1:$PORT/__oumv/rpc" --token "$CERT_TOKEN" \
  --discovery-workspace "$WORKSPACE" --discovery-home "$TOKENSAFE_HOME" \
  --markers "@$MARKERS" --fixtures "$FIXTURES" --policy \
  --report "$REPORT_DIR/python-django-query-disabled.json" --min-level 1 --quiet
check_sandbox_row "$TOKENSAFE_CERT_DB_DIR/cert.sqlite"
reset_workspace

echo "✓ Django certificates written to $REPORT_DIR"

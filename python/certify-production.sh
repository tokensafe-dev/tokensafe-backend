#!/usr/bin/env bash
# Certifies the §8 production gate on the FastAPI cert app: APP_ENV=production
# without a token answers 404 on /__oumv/rpc, the token-acknowledged instance
# serves the handshake (fixtures v28, revision v1.32).
#
#   ./certify-production.sh
#   REPORT=/tmp/python-production.json ./certify-production.sh
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
OUMV="${OUMV_REPO:-$(cd "$REPO/.." && pwd)/agent-oumv}"
REPORT="${REPORT:-$REPO/certification/python-fastapi-production.json}"
CERTIFY="$OUMV/packages/conformance/dist/cli/certify.js"
FIXTURES="$OUMV/fixtures/conformance-cases.json"
TOKEN="${OUMV_CERT_TOKEN:-oumv-cert-token}"
LOCKED_PORT="${PY_LOCKED_PORT:-18097}"
ACKED_PORT="${PY_ACKED_PORT:-18098}"
PYTHON="${PYTHON:-$HERE/.venv/bin/python}"
[ -x "$PYTHON" ] || PYTHON="$(command -v python3)"

for required in "$CERTIFY" "$FIXTURES"; do
  [ -f "$required" ] || { echo "missing $required (set OUMV_REPO and build @oumv/conformance)" >&2; exit 2; }
done

WORKSPACE="$(mktemp -d "${TMPDIR:-/tmp}/oumv-python-production.XXXXXX")"
PIDS=()
cleanup() {
  for pid in "${PIDS[@]:-}"; do kill "$pid" 2>/dev/null || true; done
  rm -rf "$WORKSPACE"
}
trap cleanup EXIT

printf 'value = 0\n' > "$WORKSPACE/conformance_fixture.py"
mkdir -p "$(dirname "$REPORT")"

start_instance() {
  local port="$1" token="$2"
  ( export APP_ENV=production TOKENSAFE_CERT_WORKSPACE="$WORKSPACE" \
      TOKENSAFE_CERT_PORT="$port" ${token:+TOKENSAFE_OUMV_AUTH_TOKEN="$token"}; \
    cd "$HERE"; exec "$PYTHON" -m uvicorn cert_app:app --host 127.0.0.1 --port "$port" --log-level warning ) \
    >"$WORKSPACE/uvicorn-$port.log" 2>&1 &
  PIDS+=("$!")
}

echo "▸ starting the locked instance (production, no acknowledgement)"
start_instance "$LOCKED_PORT" ""
echo "▸ starting the acknowledged instance (production + token)"
start_instance "$ACKED_PORT" "$TOKEN"

for port in "$LOCKED_PORT" "$ACKED_PORT"; do
  for _ in $(seq 1 120); do
    if node -e "const s=require('net').connect($port,'127.0.0.1');s.on('connect',()=>process.exit(0));s.on('error',()=>process.exit(1))" >/dev/null 2>&1; then
      break
    fi
    sleep 0.5
  done
done

node "$CERTIFY" --adapter python-fastapi --framework fastapi --profile backend \
  --url "http://127.0.0.1:$ACKED_PORT/__oumv/rpc" --token "$TOKEN" \
  --locked-url "http://127.0.0.1:$LOCKED_PORT/__oumv/rpc" \
  --production-only --fixtures "$FIXTURES" --report "$REPORT"
echo "✓ production gate certificate written to $REPORT"

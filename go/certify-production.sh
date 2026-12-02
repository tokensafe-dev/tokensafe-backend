#!/usr/bin/env bash
#
# Certifies the §8 production gate: a runtime started with APP_ENV=production and
# no explicit acknowledgement must not serve /__oumv/rpc, while the same runtime
# with the session token acknowledged serves the handshake (fixtures v28,
# revision v1.32).
#
#   ./certify-production.sh
#   REPORT=/tmp/go-production.json ./certify-production.sh
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
PROJECTS="$(cd "$REPO/.." && pwd)"
OUMV="${OUMV_REPO:-$PROJECTS/agent-oumv}"
REPORT="${REPORT:-$REPO/certification/go-stdhttp-production.json}"
CERTIFY="$OUMV/packages/conformance/dist/cli/certify.js"
FIXTURES="$OUMV/fixtures/conformance-cases.json"
TOKEN="${OUMV_CERT_TOKEN:-oumv-cert-token}"
LOCKED_PORT="${GO_LOCKED_PORT:-18095}"
ACKED_PORT="${GO_ACKED_PORT:-18096}"

for required in "$CERTIFY" "$FIXTURES"; do
  [ -f "$required" ] || { echo "missing $required (set OUMV_REPO and build @oumv/conformance)" >&2; exit 2; }
done

BUILD_DIR="$(mktemp -d "${TMPDIR:-/tmp}/oumv-go-production-build.XXXXXX")"
WORKSPACE="$(mktemp -d "${TMPDIR:-/tmp}/oumv-go-production.XXXXXX")"
PIDS=()
cleanup() {
  for pid in "${PIDS[@]:-}"; do kill "$pid" 2>/dev/null || true; done
  rm -rf "$WORKSPACE" "$BUILD_DIR"
}
trap cleanup EXIT

printf 'package cert\n' > "$WORKSPACE/cert_fixture.go"
mkdir -p "$(dirname "$REPORT")"
echo "▸ building certserver"
( cd "$REPO/go" && go build -o "$BUILD_DIR/certserver" ./cmd/certserver )

start_instance() {
  local port="$1" token="$2"
  TOKENSAFE_CERT_PRODUCTION=1 "$BUILD_DIR/certserver" \
    ${token:+-token "$token"} -addr "127.0.0.1:$port" -workspace "$WORKSPACE" \
    >"$WORKSPACE/certserver-$port.log" 2>&1 &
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

node "$CERTIFY" --adapter go-stdhttp --framework net/http --profile backend \
  --url "http://127.0.0.1:$ACKED_PORT/__oumv/rpc" --token "$TOKEN" \
  --locked-url "http://127.0.0.1:$LOCKED_PORT/__oumv/rpc" \
  --production-only --fixtures "$FIXTURES" --report "$REPORT"
echo "✓ production gate certificate written to $REPORT"

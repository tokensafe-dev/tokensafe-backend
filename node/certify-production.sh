#!/usr/bin/env bash
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
OUMV="${OUMV_REPO:-$(cd "$REPO/.." && pwd)/agent-oumv}"
node "$HERE/certify-production.mjs" \
  --certify "$OUMV/packages/conformance/dist/cli/certify.js" \
  --fixtures "$OUMV/fixtures/conformance-cases.json" \
  --report "${REPORT:-$REPO/certification/node-express-production.json}"

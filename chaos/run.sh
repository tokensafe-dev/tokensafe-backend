#!/usr/bin/env bash
#
# Chaos: SIGKILL every backend runtime in the middle of an applyEdit and prove the
# target file is exactly the old or exactly the new bytes. Reports land in
# chaos/reports/<adapter>.json; a torn file fails the script.
#
#   ./chaos/run.sh                 # all adapters that have a runnable host here
#   CHAOS_KINDS=go,python ./chaos/run.sh
#
# POSIX only (SIGKILL + process groups); Windows reports n/a.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
PROJECTS="$(cd "$REPO/.." && pwd)"
WORK="${CHAOS_WORK:-$(mktemp -d "${TMPDIR:-/tmp}/oumv-chaos.XXXXXX")}"
REPORT_DIR="$HERE/reports"
mkdir -p "$WORK" "$REPORT_DIR"
KINDS="${CHAOS_KINDS:-go,python,node,java,php,dotnet}"
DOTNET="${DOTNET:-$HOME/.dotnet/dotnet}"
[ -x "$DOTNET" ] || DOTNET="$(command -v dotnet || true)"
PYTHON_BIN="$REPO/python/.venv/bin/python"
[ -x "$PYTHON_BIN" ] || PYTHON_BIN="python3"

prepare() {
  local kind="$1" dir="$WORK/$1"
  mkdir -p "$dir"
  case "$kind" in
    go)
      python3 - "$dir/chaos_target.go" <<'PY'
import sys
path = sys.argv[1]
with open(path, "w", encoding="utf-8") as f:
    f.write("package cert\n\n")
    for i in range(120000):
        f.write(f"var Value{i} = {i}\n")
PY
      printf 'module cert.local/chaos\n\ngo 1.21\n' > "$dir/go.mod"
      ;;
    python)
      python3 - "$dir/chaos_target.py" <<'PY'
import sys
with open(sys.argv[1], "w", encoding="utf-8") as f:
    for i in range(120000):
        f.write(f"value_{i} = {i}\n")
PY
      ;;
    node)
      python3 - "$dir/chaos_target.js" <<'PY'
import sys
with open(sys.argv[1], "w", encoding="utf-8") as f:
    for i in range(120000):
        f.write(f"export const value{i} = {i};\n")
PY
      ;;
    java)
      python3 - "$dir/ChaosTarget.java" <<'PY'
import sys
with open(sys.argv[1], "w", encoding="utf-8") as f:
    f.write("class ChaosTarget {\n")
    for i in range(60000):
        f.write(f"    int value{i} = {i};\n")
    f.write("}\n")
PY
      ;;
    php)
      python3 - "$dir/chaos_target.php" <<'PY'
import sys
with open(sys.argv[1], "w", encoding="utf-8") as f:
    f.write("<?php\n")
    for i in range(120000):
        f.write(f"$value{i} = {i};\n")
PY
      ;;
    dotnet)
      python3 - "$dir/ChaosTarget.cs" <<'PY'
import sys
with open(sys.argv[1], "w", encoding="utf-8") as f:
    f.write("public class ChaosTarget {\n")
    for i in range(60000):
        f.write(f"    public int Value{i} = {i};\n")
    f.write("}\n")
PY
      ;;
  esac
}

start_cmd() {
  case "$1" in
    go) echo "$WORK/certserver -addr 127.0.0.1:{port} -workspace $WORK/go" ;;
    # The throwaway chaos host is a local dev server: name the tier explicitly,
    # because an unset tier is production and the runtime then stays fail-closed
    # (no OUMV route, no handshake) without a token.
    python) echo "env APP_ENV=development PYTHONPATH=$REPO/python TOKENSAFE_CERT_HOST=127.0.0.1 TOKENSAFE_CERT_PORT={port} $PYTHON_BIN -m uvicorn cert_app:app --host 127.0.0.1 --port {port}" ;;
    node) echo "env APP_ENV=development CHAOS_PORT={port} node $REPO/node/chaos/server.mjs" ;;
    # Both hosts are throwaway local servers: name the dev tier explicitly,
    # because an unset tier is production and the runtime then stays fail-closed
    # (no OUMV route, no handshake) without a token.
    java) echo "env APP_ENV=development java $REPO/java/src/dev/tokensafe/oumv/OumvSpring.java --root $WORK/java --port {port}" ;;
    php) echo "env APP_ENV=development php -S 127.0.0.1:{port} $REPO/php/bin/oumv-php --root $WORK/php" ;;
    # The chaos app is a throwaway local host, not a deployment: name the dev
    # tier explicitly, because ASP.NET Core defaults to Production and the
    # adapter stays fail-closed there without a token (no OUMV route, no handshake).
    dotnet) echo "env ASPNETCORE_ENVIRONMENT=Development $DOTNET run --no-build --project $REPO/dotnet/certapp --urls http://127.0.0.1:{port}" ;;
  esac
}

target() {
  case "$1" in
    go) echo chaos_target.go ;;
    python) echo chaos_target.py ;;
    node) echo chaos_target.js ;;
    java) echo ChaosTarget.java ;;
    php) echo chaos_target.php ;;
    dotnet) echo ChaosTarget.cs ;;
  esac
}

comment() {
  case "$1" in
    python|php) echo "# chaos" ;;
    *) echo "// chaos" ;;
  esac
}

if [[ "$KINDS" == *go* ]]; then
  echo "▸ building the Go certserver"
  ( cd "$REPO/go" && go build -o "$WORK/certserver" ./cmd/certserver )
fi
if [[ "$KINDS" == *dotnet* ]]; then
  echo "▸ building the .NET cert app"
  ( cd "$REPO/dotnet" && "$DOTNET" build certapp -v quiet >/dev/null )
fi
if [[ "$KINDS" == *node* ]]; then
  ( cd "$REPO/node" && pnpm build >/dev/null 2>&1 || true )
fi

failed=0
IFS=',' read -r -a kinds <<< "$KINDS"
for kind in "${kinds[@]}"; do
  echo "▸ chaos: $kind"
  prepare "$kind"
  if ! python3 "$HERE/kill_mid_edit.py" \
      --start-cmd "$(start_cmd "$kind")" \
      --workspace "$WORK/$kind" \
      --target "$(target "$kind")" \
      --append-line "$(comment "$kind")" \
      --attempts "${CHAOS_ATTEMPTS:-3}" \
      --repo-root "$REPO" \
      --report "$REPORT_DIR/$kind.json"; then
    failed=1
  fi
done
exit "$failed"

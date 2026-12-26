#!/usr/bin/env bash
# Revision v1.29: exercise the opt-in timeout family and the slow allowlisted build.
export TOKENSAFE_CONFORMANCE_TIMEOUT_CASES=1
# The certification fixture app is a local launcher, not a production deployment.
export TOKENSAFE_OUMV_AUTOMOUNT=1
export TOKENSAFE_OUMV_BUILD_ALLOWLIST="${TOKENSAFE_OUMV_BUILD_ALLOWLIST:-sleep 2}"

#
# Re-certifies the PHP sidecar against the language-neutral OUMV conformance
# fixtures (spec §10) and writes certification/php-laravel.json.
#
#   ./certify.sh
#
# What it does:
#   1. copies testdata/laravel-app into a throw-away directory (the fixtures
#      mutate files: create, patch, delete, rename);
#   2. installs the fixture's Composer dependencies and starts it as a REAL
#      Laravel application on the PHP built-in server;
#   3. runs the agent-oumv conformance CLI over stdio against that copy with
#      --app-url, so oumv/verify dispatches GET /health to the live app and the
#      real response becomes the L4 trace evidence (Level 3);
#   4. validates the produced report against schemas/conformance-report.json.
#
# The sidecar itself stays dependency-free — Composer and Laravel exist only in
# this harness, pinned and cached under ~/.tokensafe/cache.
#
# Environment:
#   PHP        php binary (default: `php` on PATH, then /opt/homebrew/bin/php,
#              then /usr/local/bin/php)
#   NODE       node binary (default: `node` on PATH)
#   OUMV_REPO  agent-oumv checkout (default: ../agent-oumv next to this repo)
#   COMPOSER_HOME  Composer cache (default: ~/.tokensafe/cache/composer)

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
ADAPTER="$HERE/bin/oumv-php"
MARKERS="$HERE/testdata/markers-php.json"
REPORT="${REPORT:-$REPO/certification/php-laravel.json}"
REPORT_DIR="$(dirname "$REPORT")"
TRANSPORT_DIR="$REPORT_DIR/transports"
OUMV_REPO="${OUMV_REPO:-$(cd "$HERE/../.." && pwd)/agent-oumv}"

if [ -z "${PHP:-}" ]; then
  PHP="$(command -v php || true)"
fi
if [ -z "${PHP:-}" ]; then
  for candidate in /opt/homebrew/bin/php /usr/local/bin/php; do
    if [ -x "$candidate" ]; then PHP="$candidate"; break; fi
  done
fi
if [ -z "${PHP:-}" ] || [ ! -x "$PHP" ]; then
  echo "php not found: install PHP 8.1+ or set PHP=/path/to/php" >&2
  exit 2
fi
NODE="${NODE:-$(command -v node || true)}"
if [ -z "${NODE:-}" ]; then
  echo "node not found: needed for the agent-oumv conformance CLI" >&2
  exit 2
fi
if [ ! -d "$OUMV_REPO" ]; then
  echo "agent-oumv checkout not found at $OUMV_REPO (set OUMV_REPO)" >&2
  exit 2
fi

FIXTURES="$OUMV_REPO/fixtures/conformance-cases.json"
CERTIFY="$OUMV_REPO/packages/conformance/dist/cli/certify.js"
REPORT_SCHEMA="$OUMV_REPO/schemas/conformance-report.json"
for required in "$FIXTURES" "$CERTIFY" "$REPORT_SCHEMA" "$MARKERS"; do
  if [ ! -f "$required" ]; then
    echo "missing required file: $required" >&2
    exit 2
  fi
done

TMP="$(mktemp -d "${TMPDIR:-/tmp}/oumv-php-certify.XXXXXX")"
TOKENSAFE_HOME="$(mktemp -d "${TMPDIR:-/tmp}/oumv-php-home.XXXXXX")"
export TOKENSAFE_HOME
APP_PID=""
HTTP_PIDS=()
cleanup() {
  for pid in "${HTTP_PIDS[@]:-}"; do
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
      kill "$pid" 2>/dev/null || true
      wait "$pid" 2>/dev/null || true
    fi
  done
  HTTP_PIDS=()
  if [ -n "$APP_PID" ] && kill -0 "$APP_PID" 2>/dev/null; then
    kill "$APP_PID" 2>/dev/null || true
    wait "$APP_PID" 2>/dev/null || true
  fi
  rm -rf "$TMP" "$TOKENSAFE_HOME"
}
trap cleanup EXIT

# §12: a symlink inside the workspace that resolves outside it must be refused.
seed_symlink() {
  local ws="$1"
  printf 'SECRET\n' > "$(dirname "$ws")/oumv_conformance_outside.txt"
  ln -sfn ../oumv_conformance_outside.txt "$ws/__oumv_conformance_symlink.txt"
}

# --- Composer: from PATH, else a pinned phar (the same managed-download pattern
# the engine uses for its Python runtime). The sidecar never needs it; only this
# harness does, to install the real Laravel application.
COMPOSER_VERSION="2.8.4"
COMPOSER_SHA256="c4c4e2e1beab0ea04e0bd042a5dbba9feda1fbf5eda0d36203958edd343c0a8a"
CACHE="${TOKENSAFE_CACHE_DIR:-$HOME/.tokensafe/cache}"
COMPOSER=""
if command -v composer >/dev/null 2>&1; then
  COMPOSER="$(command -v composer)"
else
  PHAR="$CACHE/composer-$COMPOSER_VERSION.phar"
  if [ ! -f "$PHAR" ]; then
    command -v curl >/dev/null 2>&1 || { echo "curl is required to fetch Composer $COMPOSER_VERSION" >&2; exit 2; }
    mkdir -p "$CACHE"
    curl -fsSL -o "$PHAR" "https://getcomposer.org/download/$COMPOSER_VERSION/composer.phar"
    if command -v sha256sum >/dev/null 2>&1; then
      echo "$COMPOSER_SHA256  $PHAR" | sha256sum -c - >/dev/null
    else
      echo "$COMPOSER_SHA256  $PHAR" | shasum -a 256 -c - >/dev/null
    fi
  fi
  COMPOSER="$PHP $PHAR"
fi
export COMPOSER_HOME="${COMPOSER_HOME:-$CACHE/composer}"

cp -R "$HERE/testdata/laravel-app" "$TMP/app"
seed_symlink "$TMP/app"
echo "▸ php: $("$PHP" -r 'echo PHP_VERSION;') ($PHP)"
echo "▸ workspace: $TMP/app (throw-away copy of testdata/laravel-app)"
echo "▸ installing the fixture's Composer dependencies (Composer: $COMPOSER)"
# The fixture ships a composer.lock, so this is a resolved install (no version
# resolution against a moving Packagist) and COMPOSER_NO_AUDIT keeps advisory
# noise from failing a certification that is about the OUMV wire, not the fixture.
( cd "$TMP/app" && COMPOSER_NO_AUDIT=1 $COMPOSER install --no-interaction --no-progress )

APP_PORT="$("$NODE" -e 'const s=require("net").createServer();s.listen(0,"127.0.0.1",()=>{console.log(s.address().port);s.close();});')"
APP_LOG="$(dirname "$TMP")/$(basename "$TMP").laravel.log"
echo "▸ starting the Laravel app on 127.0.0.1:$APP_PORT"
# The fixture's dry-run sandbox needs a real connection: the middleware opens a
# transaction on the application's own session and proves the rollback by reading
# the probe row afterwards. A file-backed SQLite database keeps that honest (an
# in-memory database would be a different database per connection).
mkdir -p "$TMP/app/database"
: > "$TMP/app/database/database.sqlite"
( cd "$TMP/app" && SESSION_DRIVER=array CACHE_STORE=array QUEUE_CONNECTION=sync \
    DB_CONNECTION=sqlite DB_DATABASE="$TMP/app/database/database.sqlite" \
    exec "$PHP" -S "127.0.0.1:$APP_PORT" -t public ) >"$APP_LOG" 2>&1 &
APP_PID=$!
APP_READY=0
for _ in $(seq 1 120); do
  if ! kill -0 "$APP_PID" 2>/dev/null; then
    echo "✗ the Laravel app exited early; log:" >&2
    tail -40 "$APP_LOG" >&2
    exit 1
  fi
  if "$PHP" -r 'exit(@file_get_contents("http://127.0.0.1:" . $argv[1] . "/health") === false ? 1 : 0);' "$APP_PORT" 2>/dev/null; then
    APP_READY=1
    break
  fi
  sleep 0.25
done
[ "$APP_READY" -eq 1 ] || { echo "✗ the Laravel app did not answer /health; log:" >&2; tail -40 "$APP_LOG" >&2; exit 1; }
APP_URL="http://127.0.0.1:$APP_PORT"
echo "▸ app under test: $APP_URL (verify dispatches here; each response is an L4 trace)"
echo "▸ fixtures: $FIXTURES"
echo "▸ adapter: $ADAPTER"
echo

mkdir -p "$REPORT_DIR" "$TRANSPORT_DIR"

set +e
# §14.2: a SQLite database for the read-only query cases; the sidecar opens it
# through PDO and puts the connection in read-only mode.
DB_FILE="$TMP/oumv-cert.db"
"$NODE" "$CERTIFY" \
  --adapter php-laravel \
  --framework laravel \
  --profile backend \
  --fixtures "$FIXTURES" \
  --stdio "$PHP $ADAPTER --root $TMP/app --stdio --app-url $APP_URL --db sqlite:$DB_FILE" \
  --markers "@$MARKERS" \
  --report "$REPORT" \
  --min-level 3
certify_exit=$?
set -e

if [ ! -f "$REPORT" ]; then
  echo "✗ the certifier produced no report (exit $certify_exit)" >&2
  exit 1
fi

# Validate the artifact against schemas/conformance-report.json and enforce the
# honest claim: with --app-url the L4 trace case has real evidence, so every case
# must pass and the attained level is 3.
set +e
"$NODE" -e '
const fs = require("node:fs");
const [reportPath, schemaPath, ajvPath] = process.argv.slice(1);
const ajvModule = require(ajvPath);
const Ajv2020 = ajvModule.default?.default ?? ajvModule.default ?? ajvModule;
const report = JSON.parse(fs.readFileSync(reportPath, "utf8"));
const schema = JSON.parse(fs.readFileSync(schemaPath, "utf8"));
const validate = new Ajv2020({ allErrors: true, strict: false }).compile(schema);
if (!validate(report)) {
  console.error("✗ report violates schemas/conformance-report.json:");
  for (const error of validate.errors ?? []) console.error(`  - ${error.instancePath || "/"}: ${error.message}`);
  process.exit(2);
}
console.log("▸ report schema: valid");
const failures = report.cases.filter((c) => c.status !== "passed");
for (const c of failures) {
  console.log(`  ✗ L${c.level} ${c.id}${c.error ? " — " + c.error : ""}`);
}
for (const level of [1, 2, 3]) {
  const cases = report.cases.filter((c) => c.level === level);
  const green = cases.every((c) => c.status === "passed");
  console.log(`▸ level ${level}: ${green ? "passed" : "failed"} (${cases.filter((c) => c.status === "passed").length}/${cases.length})`);
}
console.log(`▸ attainedLevel: ${report.attainedLevel} · ${report.passed}/${report.total} cases passed`);
if (failures.length || report.attainedLevel < 3) process.exit(1);
' -- "$REPORT" "$REPORT_SCHEMA" "$OUMV_REPO/node_modules/ajv/dist/2020.js"
schema_exit=$?
set -e

echo
echo "== HTTP wire probe (raw frames + §9.2 registry on the real HTTP surface)"
# php -S re-executes the router per request, so sessions/traces/idempotency are not
# shared across requests: a full L3 claim is impossible in HTTP mode. The stdio
# report above is the L3 certificate; this probe proves the HTTP framing family and
# the discovery registry on the same sidecar.
cp -R "$HERE/testdata/laravel-app" "$TMP/app-http"
seed_symlink "$TMP/app-http"
HTTP_PORT="$("$NODE" -e 'const s=require("net").createServer();s.listen(0,"127.0.0.1",()=>{console.log(s.address().port);s.close();});')"
"$NODE" "$OUMV_REPO/scripts/seed-descriptor.mjs" --workspace "$TMP/app-http" --profile frontend --home "$TOKENSAFE_HOME" >/dev/null
"$NODE" -e '
const fs = require("node:fs");
const [src, dest] = process.argv.slice(1);
const spec = JSON.parse(fs.readFileSync(src, "utf8"));
const out = {
  ...spec,
  cases: spec.cases.filter((c) => c.id === "handshake-negotiates-capabilities"),
  pushCases: [],
  capabilityCases: [],
  authCases: [],
  absenceCases: [],
  policyCases: [],
  browserCases: [],
  sessionCases: [],
};
fs.writeFileSync(dest, JSON.stringify(out, null, 2) + "\n");
' -- "$FIXTURES" "$TMP/wire-fixtures.json"
# 4 isolated single-process `php -S` workers behind a least-busy raw TCP dispatcher:
# Linux `php -S` with PHP_CLI_SERVER_WORKERS>1 shares one listening FD across workers
# calling select(), so one hot worker can accept both `oumv/build` and `oumv/cancel`
# sockets and starve the cancel until the 2s build finishes. Separate processes behind
# a raw TCP pipe preserve every wire byte/header while guaranteeing free-worker routing.
PCNTL_FORK="$( "$PHP" -r 'echo function_exists("pcntl_fork") ? "yes" : "no";' )"
WORKER_PORTS=()
for i in 1 2 3 4; do
  WP="$("$NODE" -e 'const s=require("net").createServer();s.listen(0,"127.0.0.1",()=>{console.log(s.address().port);s.close();});')"
  WORKER_PORTS+=("$WP")
  ( cd "$TMP/app-http" && SESSION_DRIVER=array CACHE_STORE=array QUEUE_CONNECTION=sync \
      PHP_CLI_SERVER_WORKERS=1 exec "$PHP" -S "127.0.0.1:$WP" "$ADAPTER" --root "$TMP/app-http" --register \
        --app-url "$APP_URL" --db "sqlite:$TMP/oumv-cert-http.db" ) >"$TMP/http-w$i.log" 2>&1 &
  HTTP_PIDS+=("$!")
done
for idx in "${!WORKER_PORTS[@]}"; do
  WP="${WORKER_PORTS[$idx]}"
  WPID="${HTTP_PIDS[$idx]}"
  W_READY=0
  for _ in $(seq 1 120); do
    if ! kill -0 "$WPID" 2>/dev/null; then
      echo "✗ PHP HTTP worker $((idx + 1)) exited early; log:" >&2
      tail -40 "$TMP/http-w$((idx + 1)).log" >&2
      exit 1
    fi
    if "$PHP" -r 'exit(@file_get_contents("http://127.0.0.1:" . $argv[1] . "/__oumv/health") === false ? 1 : 0);' "$WP" 2>/dev/null; then
      W_READY=1
      break
    fi
    sleep 0.25
  done
  [ "$W_READY" -eq 1 ] || { echo "✗ PHP HTTP worker $((idx + 1)) did not answer /__oumv/health; log:" >&2; tail -40 "$TMP/http-w$((idx + 1)).log" >&2; exit 1; }
done
WORKER_PORTS_CSV="$(IFS=,; echo "${WORKER_PORTS[*]}")"
"$NODE" -e '
const net = require("node:net");
const listenPort = Number(process.argv[1]);
const workers = process.argv[2].split(",").map((p) => ({ port: Number(p), busy: 0 }));
let cursor = 0;
function pickWorker() {
  let best = cursor;
  let bestBusy = workers[best].busy;
  for (let i = 1; i < workers.length; i++) {
    const idx = (cursor + i) % workers.length;
    if (workers[idx].busy < bestBusy) {
      best = idx;
      bestBusy = workers[idx].busy;
    }
  }
  cursor = (best + 1) % workers.length;
  return workers[best];
}
const server = net.createServer((client) => {
  const w = pickWorker();
  w.busy += 1;
  let released = false;
  const release = () => {
    if (!released) {
      released = true;
      w.busy -= 1;
    }
  };
  const upstream = net.connect(w.port, "127.0.0.1");
  upstream.on("error", () => {
    client.destroy();
    release();
  });
  client.on("error", () => {
    upstream.destroy();
  });
  upstream.once("close", release);
  client.once("close", () => {
    if (!upstream.destroyed) upstream.destroy();
    release();
  });
  client.pipe(upstream);
  upstream.pipe(client);
});
server.listen(listenPort, "127.0.0.1");
process.on("SIGTERM", () => server.close(() => process.exit(0)));
' "$HTTP_PORT" "$WORKER_PORTS_CSV" >"$TMP/http-dispatch.log" 2>&1 &
DISPATCH_PID=$!
HTTP_PIDS+=("$DISPATCH_PID")
HTTP_READY=0
for _ in $(seq 1 80); do
  if ! kill -0 "$DISPATCH_PID" 2>/dev/null; then
    echo "✗ the PHP HTTP TCP dispatcher exited early; log:" >&2
    tail -40 "$TMP/http-dispatch.log" >&2
    exit 1
  fi
  if "$PHP" -r 'exit(@file_get_contents("http://127.0.0.1:" . $argv[1] . "/__oumv/health") === false ? 1 : 0);' "$HTTP_PORT" 2>/dev/null; then
    HTTP_READY=1
    break
  fi
  sleep 0.1
done
[ "$HTTP_READY" -eq 1 ] || { echo "✗ the PHP HTTP TCP dispatcher did not answer /__oumv/health; log:" >&2; tail -40 "$TMP/http-dispatch.log" >&2; exit 1; }
echo "▸ php HTTP worker pool: 4 independent php -S workers behind raw TCP dispatcher (pcntl_fork=$PCNTL_FORK)"
# The certifier reports only `cancelled=false` when this case fails, and that is
# ambiguous: the cancel found the build already finished, or it never saw it at
# all. The adapter distinguishes the two (`finished` vs `not_running`) and no one
# else prints the answer, so ask the same question directly, once, before the
# certifier takes the surface. Costs one build.
if [ "$PCNTL_FORK" = "yes" ] && command -v curl >/dev/null 2>&1; then
  RPC="http://127.0.0.1:$HTTP_PORT/__oumv/rpc"
  PROBE_SESSION="$(curl -s -X POST -H 'Content-Type: application/json' \
    -d '{"jsonrpc":"2.0","id":"probe-handshake","method":"oumv/handshake","params":{"protocolVersion":"1.0.0"}}' "$RPC" \
    | "$NODE" -e 'let raw="";process.stdin.on("data",(c)=>{raw+=c}).on("end",()=>{let id="";try{id=String(JSON.parse(raw).result.sessionId||"")}catch{}process.stdout.write(id)})')"
  PROBE_ID="probe-cancel-$$"
  curl -s -o "$TMP/probe-build.json" -X POST -H 'Content-Type: application/json' \
    -d "{\"jsonrpc\":\"2.0\",\"id\":\"$PROBE_ID\",\"method\":\"oumv/build\",\"params\":{\"command\":\"sleep 2\",\"timeoutMs\":5000,\"requestId\":\"$PROBE_ID\",\"sessionId\":\"$PROBE_SESSION\"}}" \
    "$RPC" &
  PROBE_BUILD_PID=$!
  sleep 0.05
  PROBE_CANCEL="$(curl -s -X POST -H 'Content-Type: application/json' \
    -d "{\"jsonrpc\":\"2.0\",\"id\":\"$PROBE_ID-cancel\",\"method\":\"oumv/cancel\",\"params\":{\"requestId\":\"$PROBE_ID\",\"sessionId\":\"$PROBE_SESSION\"}}" "$RPC")"
  wait "$PROBE_BUILD_PID" || true
  PROBE_BUILD="$("$NODE" -e 'const r=require(process.argv[1]);const e=r.error;process.stdout.write(e?e.code+" "+String((e.data&&e.data.reason)||""):"a result")' -- "$TMP/probe-build.json")"
  echo "▸ cancel probe: cancel ${PROBE_CANCEL} · build ${PROBE_BUILD}"
fi
echo "  endpoint: http://127.0.0.1:$HTTP_PORT/__oumv/rpc"
set +e
"$NODE" "$CERTIFY" --adapter php-laravel --framework laravel --profile backend \
  --url "http://127.0.0.1:$HTTP_PORT/__oumv/rpc" --quiet \
  --fixtures "$TMP/wire-fixtures.json" --markers "@$MARKERS" \
  --discovery-workspace "$TMP/app-http" --discovery-home "$TOKENSAFE_HOME" \
  --report "$TRANSPORT_DIR/php-laravel-http-wire.json" --min-level 1
http_exit=$?
set -e
for pid in "${HTTP_PIDS[@]:-}"; do
  kill "$pid" 2>/dev/null || true
done
for pid in "${HTTP_PIDS[@]:-}"; do
  wait "$pid" 2>/dev/null || true
done
HTTP_PIDS=()
"$NODE" -e '
const r = require(process.argv[1]);
const bad = r.cases.filter((c) => c.status !== "passed");
const wire = r.cases.filter((c) => c.id.startsWith("http-"));
const discovery = r.cases.filter((c) => c.id.startsWith("discovery-"));
console.log("  HTTP probe: " + r.passed + "/" + r.total + " · " + wire.length + " wire cases · " +
  discovery.length + " discovery cases" + (bad.length ? " FAILURES:" : ""));
// Same shape as the stdio report above: the id alone says which case failed,
// the error says why (a bare 14/15 is not diagnosable from a CI log).
for (const c of bad) console.log("    ✗ L" + c.level + " " + c.id + (c.error ? " — " + c.error : ""));
if (bad.length || wire.length < 6 || discovery.length < 1) process.exit(1);
' -- "$TRANSPORT_DIR/php-laravel-http-wire.json"
echo "  exit code from the run: $http_exit (0 expected)"

echo
echo "== read-only profile (§8.5): method absence, proven by the read-only-* cases"
cp -R "$HERE/testdata/laravel-app" "$TMP/ro-app"
seed_symlink "$TMP/ro-app"
RO_REPORT="${REPORT%.json}-readonly.json"
set +e
"$NODE" "$CERTIFY" \
  --adapter php-laravel \
  --framework laravel \
  --profile backend \
  --fixtures "$FIXTURES" \
  --stdio "$PHP $ADAPTER --root $TMP/ro-app --stdio --read-only" \
  --markers "@$MARKERS" \
  --report "$RO_REPORT" \
  --min-level 1 --quiet >/dev/null 2>&1
set -e
"$NODE" -e '
const r = require(process.argv[1]);
const ro = r.cases.filter((c) => c.id.startsWith("read-only-"));
const failed = ro.filter((c) => c.status !== "passed");
const unexpected = r.cases.filter((c) => c.status !== "passed");
console.log("  read-only: level " + r.attainedLevel + " · " + r.passed + "/" + r.total + " · " + ro.length + " read-only cases");
if (ro.length < 6) { console.error("✗ the read-only cases are missing from the report"); process.exit(1); }
if (failed.length) { console.error("✗ read-only failures: " + failed.map((c) => c.id + ": " + c.error).join("; ")); process.exit(1); }
if (unexpected.length) { console.error("✗ unexpected failures: " + unexpected.map((c) => c.id).join(", ")); process.exit(1); }
' -- "$RO_REPORT"

echo
echo "report: $REPORT"
if [ "$schema_exit" -ne 0 ]; then
  echo "✗ certification failed its own level/schema gate" >&2
  exit 1
fi
if [ "$certify_exit" -ne 0 ]; then
  echo "✓ certified at the level recorded in the report (certifier exit $certify_exit reflects the recorded failures)"
else
  echo "✓ certified at the level recorded in the report"
fi
exit 0

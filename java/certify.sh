#!/usr/bin/env bash
# Revision v1.29: exercise the opt-in timeout family and the slow allowlisted build.
export TOKENSAFE_CONFORMANCE_TIMEOUT_CASES=1
# The certification fixture app is a local launcher, not a production deployment.
export TOKENSAFE_OUMV_AUTOMOUNT=1
export TOKENSAFE_OUMV_BUILD_ALLOWLIST="${TOKENSAFE_OUMV_BUILD_ALLOWLIST:-sleep 2}"

#
# Re-certify the JDK-only Spring adapter against the language-neutral OUMV
# fixtures (spec §10) and validate the produced report against
# agent-oumv/schemas/conformance-report.json.
#
# The fixture project is copied to a throwaway directory first, so the git
# worktree is never mutated by the conformance run (applyEdit cases create,
# patch, delete and rename files).
#
# Level 3 needs real L4 traces, so this harness boots the fixture as a REAL
# Spring Boot application and starts the sidecar with --app-url: oumv/verify
# dispatches GET /api/products to that application and records the response.
# The adapter itself stays dependency-free — Maven and Spring exist only here,
# pinned and cached under ~/.tokensafe/cache.
#
#   ./certify.sh            # HTTP profile -> certification/java-spring.json; stdio -> transports/
#   ./certify.sh --http     # accepted for compatibility; HTTP is always the certified profile
#
# Environment overrides:
#   OUMV_REPO   path to the agent-oumv checkout (default: ../agent-oumv)
#   REPORT      report path (default: <repo>/certification/java-spring.json)
#   MAVEN_HOME  Maven installation to use (default: `mvn` on PATH, else a pinned download)
#
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
PROJECTS="$(cd "$REPO/.." && pwd)"
OUMV="${OUMV_REPO:-$PROJECTS/agent-oumv}"
REPORT="${REPORT:-$REPO/certification/java-spring.json}"
TRANSPORT_DIR="$(dirname "$REPORT")/transports"
MIN_LEVEL="${MIN_LEVEL:-3}"
ADAPTER="$HERE/src/dev/tokensafe/oumv/OumvSpring.java"
MARKERS="$HERE/testdata/markers-spring.json"
FIXTURES="$OUMV/fixtures/conformance-cases.json"
CERTIFY="$OUMV/packages/conformance/dist/cli/certify.js"
VERIFY_FILE="$HERE/testdata/plain/Probe.java"

WITH_HTTP=0
for arg in "$@"; do
  case "$arg" in
    --http) WITH_HTTP=1 ;;
    -h|--help) sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown argument: $arg" >&2; exit 2 ;;
  esac
done

command -v java >/dev/null 2>&1 || { echo "java (JDK 17+) is required" >&2; exit 2; }
command -v node >/dev/null 2>&1 || { echo "node is required for oumv-certify" >&2; exit 2; }
[ -f "$CERTIFY" ] || { echo "certify CLI not found: $CERTIFY (set OUMV_REPO)" >&2; exit 2; }
[ -f "$FIXTURES" ] || { echo "fixtures not found: $FIXTURES (set OUMV_REPO)" >&2; exit 2; }
[ -f "$MARKERS" ] || { echo "markers not found: $MARKERS" >&2; exit 2; }
[ -f "$VERIFY_FILE" ] || { echo "verify fixture not found: $VERIFY_FILE" >&2; exit 2; }

WORK="$(mktemp -d "${TMPDIR:-/tmp}/oumv-java-certify.XXXXXX")"
TOKENSAFE_HOME="$(mktemp -d "${TMPDIR:-/tmp}/oumv-java-home.XXXXXX")"
export TOKENSAFE_HOME
SERVER_PID=""
APP_PID=""
cleanup() {
  if [ -n "$SERVER_PID" ] && kill -0 "$SERVER_PID" 2>/dev/null; then
    kill "$SERVER_PID" 2>/dev/null || true
    wait "$SERVER_PID" 2>/dev/null || true
  fi
  if [ -n "$APP_PID" ] && kill -0 "$APP_PID" 2>/dev/null; then
    kill "$APP_PID" 2>/dev/null || true
    wait "$APP_PID" 2>/dev/null || true
  fi
  rm -rf "$WORK" "$TOKENSAFE_HOME"
}
trap cleanup EXIT

# §12: a symlink inside the workspace that resolves outside it must be refused.
seed_symlink() {
  local ws="$1"
  printf 'SECRET\n' > "$(dirname "$ws")/oumv_conformance_outside.txt"
  ln -sfn ../oumv_conformance_outside.txt "$ws/__oumv_conformance_symlink.txt"
}

# --- Maven: from PATH, else a pinned distribution (the same managed-download
# pattern the engine uses for its Python runtime). The adapter never needs it;
# only this harness does, to build the real Spring application.
MAVEN_VERSION="3.9.9"
MAVEN_SHA256="7a9cdf674fc1703d6382f5f330b3d110ea1b512b51f1652846d9e4e8a588d766"
verify_sha256() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum -c -
  else
    shasum -a 256 -c -
  fi
}
MVN=""
if [ -n "${MAVEN_HOME:-}" ] && [ -x "$MAVEN_HOME/bin/mvn" ]; then
  MVN="$MAVEN_HOME/bin/mvn"
elif command -v mvn >/dev/null 2>&1; then
  MVN="$(command -v mvn)"
else
  CACHE="${TOKENSAFE_CACHE_DIR:-$HOME/.tokensafe/cache}"
  MAVEN_DIR="$CACHE/apache-maven-$MAVEN_VERSION"
  if [ ! -x "$MAVEN_DIR/bin/mvn" ]; then
    command -v curl >/dev/null 2>&1 || { echo "curl is required to fetch Maven $MAVEN_VERSION" >&2; exit 2; }
    mkdir -p "$CACHE"
    ARCHIVE="$CACHE/apache-maven-$MAVEN_VERSION-bin.tar.gz"
    [ -f "$ARCHIVE" ] || curl -fsSL -o "$ARCHIVE" \
      "https://archive.apache.org/dist/maven/maven-3/$MAVEN_VERSION/binaries/apache-maven-$MAVEN_VERSION-bin.tar.gz"
    echo "$MAVEN_SHA256  $ARCHIVE" | verify_sha256 >/dev/null
    tar -xzf "$ARCHIVE" -C "$CACHE"
  fi
  MVN="$MAVEN_DIR/bin/mvn"
fi

cp -R "$HERE/testdata/spring-app" "$WORK/app"
seed_symlink "$WORK/app"
mkdir -p "$WORK/classes"
mkdir -p "$(dirname "$REPORT")" "$TRANSPORT_DIR"

echo "▸ workspace copy: $WORK/app"
echo "▸ building the Spring Boot fixture app (Maven: $MVN)"
( cd "$WORK/app" && "$MVN" -q -B -DskipTests package )
APP_JAR="$WORK/app/target/oumv-spring-fixture.jar"
[ -f "$APP_JAR" ] || { echo "✗ Maven did not produce $APP_JAR" >&2; exit 1; }

APP_PORT="$(node -e 'const s=require("net").createServer();s.listen(0,"127.0.0.1",()=>{console.log(s.address().port);s.close();});')"
APP_LOG="$(dirname "$WORK")/$(basename "$WORK").spring.log"
echo "▸ starting the Spring Boot app on 127.0.0.1:$APP_PORT"
( exec java -jar "$APP_JAR" --server.address=127.0.0.1 --server.port="$APP_PORT" ) >"$APP_LOG" 2>&1 &
APP_PID=$!
APP_READY=0
for _ in $(seq 1 240); do
  if ! kill -0 "$APP_PID" 2>/dev/null; then
    echo "✗ the Spring Boot app exited early; log:" >&2
    tail -40 "$APP_LOG" >&2
    exit 1
  fi
  if curl -fsS "http://127.0.0.1:$APP_PORT/api/products" >/dev/null 2>&1; then
    APP_READY=1
    break
  fi
  sleep 0.25
done
[ "$APP_READY" -eq 1 ] || { echo "✗ the Spring Boot app did not answer /api/products; log:" >&2; tail -40 "$APP_LOG" >&2; exit 1; }
APP_URL="http://127.0.0.1:$APP_PORT"
echo "▸ app under test: $APP_URL (verify dispatches here; each response is an L4 trace)"

# --- §14.2 read-only query: a JDBC driver is harness-only, pinned and cached the
# same way Maven is. The sidecar itself stays dependency-free.
SQLITE_VERSION="3.47.1.0"
SQLITE_SHA256="4164d95347aeab42b754cabb7945b93e54f29ddb2eded967dbe979b4045cb685"
CACHE="${TOKENSAFE_CACHE_DIR:-$HOME/.tokensafe/cache}"
SQLITE_JAR="$CACHE/sqlite-jdbc-$SQLITE_VERSION.jar"
if [ ! -f "$SQLITE_JAR" ]; then
  mkdir -p "$CACHE"
  curl -fsSL -o "$SQLITE_JAR" \
    "https://repo1.maven.org/maven2/org/xerial/sqlite-jdbc/$SQLITE_VERSION/sqlite-jdbc-$SQLITE_VERSION.jar"
fi
echo "$SQLITE_SHA256  $SQLITE_JAR" | verify_sha256 >/dev/null
DB_FILE="$WORK/oumv-cert.db"
JDBC_CLASSPATH="$SQLITE_JAR"
echo "▸ query database: jdbc:sqlite:$DB_FILE (sqlite-jdbc $SQLITE_VERSION)"

echo "▸ verify command for non-endpoint targets: javac -d $WORK/classes {file}"
echo

STDIO_CMD="java --class-path \"$JDBC_CLASSPATH\" \"$ADAPTER\" --root \"$WORK/app\" --stdio --verify-file \"$VERIFY_FILE\" --verify-cmd \"javac -d $WORK/classes {file}\" --app-url \"$APP_URL\" --db \"jdbc:sqlite:$DB_FILE\""

set +e
node "$CERTIFY" \
  --adapter java-spring \
  --framework spring \
  --profile backend \
  --stdio "$STDIO_CMD" \
  --fixtures "$FIXTURES" \
  --markers "@$MARKERS" \
  --report "$TRANSPORT_DIR/java-spring-stdio.json" \
  --min-level "$MIN_LEVEL"
CERTIFY_EXIT=$?
set -e

# oumv-certify exits 1 when any case fails. One Level 3 case
# (observe-l4-returns-recorded-traces) is expected to fail: this sidecar never
# runs the application, so no live trace exists to report. Judgement below is
# therefore made on the report, not on the raw exit code.
if [ "$CERTIFY_EXIT" -ne 0 ] && [ "$CERTIFY_EXIT" -ne 1 ]; then
  echo "✗ oumv-certify failed with exit code $CERTIFY_EXIT" >&2
  exit "$CERTIFY_EXIT"
fi

echo
echo "== validating $TRANSPORT_DIR/java-spring-stdio.json"

node -e '
const fs = require("fs");
const [reportPath, oumvRepo, minLevelRaw] = process.argv.slice(1);
const minLevel = Number(minLevelRaw);
const report = JSON.parse(fs.readFileSync(reportPath, "utf8"));

let schemaOk = true;
try {
  const Ajv2020 = require(oumvRepo + "/node_modules/ajv/dist/2020.js").default;
  const schema = JSON.parse(fs.readFileSync(oumvRepo + "/schemas/conformance-report.json", "utf8"));
  const validate = new Ajv2020({ allErrors: true, strict: false }).compile(schema);
  schemaOk = validate(report);
  if (!schemaOk) {
    console.error("schema errors:", JSON.stringify(validate.errors, null, 1));
  }
} catch (err) {
  console.warn("! ajv unavailable, skipping JSON-schema validation:", err.message);
}

// No case may fail: with --app-url the L4 trace case has real evidence, so a
// Level 3 claim is the only honest one.
const failures = report.cases.filter((c) => c.status !== "passed");
const levelOk = report.attainedLevel >= minLevel;
const certified = schemaOk && failures.length === 0 && levelOk;

console.log("  attainedLevel : " + report.attainedLevel + " (required >= " + minLevel + ")");
console.log("  passed/total  : " + report.passed + "/" + report.total);
console.log("  levels        : " + JSON.stringify(report.levels));
console.log("  schema valid  : " + schemaOk);
for (const c of failures) {
  console.log("  FAILURE (" + c.level + "): " + c.id + " — " + c.error);
}
if (!certified) {
  console.error("✗ certification claim not met");
  process.exit(1);
}
console.log("✓ certified: adapter java-spring attains OUMV Level " + report.attainedLevel +
  " with " + report.passed + "/" + report.total + " fixtures v" + report.fixtureVersion);
' "$TRANSPORT_DIR/java-spring-stdio.json" "$OUMV" "$MIN_LEVEL"

echo
echo "== HTTP run (the certified profile: raw frames + §9.2 registry)"
# The stdio run above mutated $WORK/app (create/patch/delete/rename cases), so the
# HTTP run needs its own pristine copy of the fixture project.
cp -R "$HERE/testdata/spring-app" "$WORK/app-http"
seed_symlink "$WORK/app-http"
mkdir -p "$WORK/classes-http"
node "$OUMV/scripts/seed-descriptor.mjs" --workspace "$WORK/app-http" --profile frontend --home "$TOKENSAFE_HOME" >/dev/null
java --class-path "$JDBC_CLASSPATH" "$ADAPTER" --root "$WORK/app-http" --port 0 \
  --verify-file "$VERIFY_FILE" --verify-cmd "javac -d $WORK/classes-http {file}" \
  --app-url "$APP_URL" --db "jdbc:sqlite:$WORK/oumv-cert-http.db" \
  --sandbox-rollback \
  >"$WORK/http.out" 2>"$WORK/http.err" &
SERVER_PID=$!
for _ in $(seq 1 100); do
  grep -q "url=" "$WORK/http.err" 2>/dev/null && break
  sleep 0.1
done
URL="$(grep -o 'url=http://[^ ]*' "$WORK/http.err" | head -1 | cut -d= -f2)"
if [ -z "$URL" ]; then
  echo "✗ could not start the HTTP server" >&2
  cat "$WORK/http.err" >&2
  exit 1
fi
echo "  endpoint: $URL"
set +e
node "$CERTIFY" --adapter java-spring --framework spring --profile backend \
  --url "$URL" --quiet --fixtures "$FIXTURES" --markers "@$MARKERS" \
  --discovery-workspace "$WORK/app-http" --discovery-home "$TOKENSAFE_HOME" \
  --report "$REPORT" --min-level "$MIN_LEVEL"
HTTP_EXIT=$?
set -e
node -e '
const r = require(process.argv[1]);
const bad = r.cases.filter((c) => c.status !== "passed");
console.log("  HTTP: level " + r.attainedLevel + " · " + r.passed + "/" + r.total +
  (bad.length ? " · FAILURES: " + bad.map((c) => c.id).join(", ") : " · all cases passed"));
if (r.attainedLevel < Number(process.argv[2]) || bad.length) process.exit(1);
' "$REPORT" "$MIN_LEVEL"
kill "$SERVER_PID" 2>/dev/null || true
wait "$SERVER_PID" 2>/dev/null || true
SERVER_PID=""
echo "  exit code from the run: $HTTP_EXIT (0 expected)"

echo
echo "== read-only profile (§8.5): method absence, proven by the read-only-* cases"
cp -R "$HERE/testdata/spring-app" "$WORK/app-ro"
seed_symlink "$WORK/app-ro"
RO_REPORT="${REPORT%.json}-readonly.json"
RO_STDIO_CMD="java \"$ADAPTER\" --root \"$WORK/app-ro\" --stdio --read-only --verify-file \"$VERIFY_FILE\""
set +e
node "$CERTIFY" --adapter java-spring --framework spring --profile backend \
  --stdio "$RO_STDIO_CMD" --fixtures "$FIXTURES" --markers "@$MARKERS" \
  --report "$RO_REPORT" --min-level 1 --quiet >/dev/null 2>&1
set -e
node -e '
const r = require(process.argv[1]);
const ro = r.cases.filter((c) => c.id.startsWith("read-only-"));
const failed = ro.filter((c) => c.status !== "passed");
const unexpected = r.cases.filter((c) => c.status !== "passed");
console.log("  read-only: level " + r.attainedLevel + " · " + r.passed + "/" + r.total +
  " · " + ro.length + " read-only cases");
if (ro.length < 6) { console.error("✗ the read-only cases are missing from the report"); process.exit(1); }
if (failed.length) { console.error("✗ read-only failures: " + failed.map((c) => c.id + ": " + c.error).join("; ")); process.exit(1); }
if (unexpected.length) { console.error("✗ unexpected failures: " + unexpected.map((c) => c.id).join(", ")); process.exit(1); }
' "$RO_REPORT"

echo
echo "report: $REPORT"

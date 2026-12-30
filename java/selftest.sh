#!/usr/bin/env bash
#
# JDK-only self-test for the Spring OUMV adapter.
#
# It copies the fixture project to a throwaway directory (the repository is never
# touched), compiles the adapter + Selftest with javac, and exercises handshake,
# observe L0-L3, getSource, applyEdit patch/OCC/guards, verify, understand and the
# session lifecycle over the stdio transport. No Node, no Maven, no Gradle.
#
#   ./selftest.sh
#
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$HERE/src/dev/tokensafe/oumv"

command -v java >/dev/null 2>&1 || { echo "java (JDK 17+) is required" >&2; exit 2; }
command -v javac >/dev/null 2>&1 || { echo "javac (JDK 17+) is required" >&2; exit 2; }

WORK="$(mktemp -d "${TMPDIR:-/tmp}/oumv-java-selftest.XXXXXX")"
kill_tree() {
  local pid="$1"
  local child
  for child in $(pgrep -P "$pid" 2>/dev/null || true); do
    kill_tree "$child"
  done
  kill "$pid" 2>/dev/null || true
}
cleanup() {
  local child
  for child in $(pgrep -P "$$" 2>/dev/null || true); do
    kill_tree "$child"
  done
  rm -rf "$WORK"
}
trap cleanup EXIT

cp -R "$HERE/testdata/spring-app" "$WORK/app"
cp -R "$HERE/testdata/plain" "$WORK/plain"
mkdir -p "$WORK/classes" "$WORK/adapter-classes"

echo "== compiling adapter + selftest (javac, no dependencies)"
javac -d "$WORK/adapter-classes" "$SRC/OumvSpring.java" "$SRC/Selftest.java" "$SRC/OumvDryRunDataSourceProxy.java" "$SRC/OumvOutboundGuard.java" "$SRC/OumvEphemeralDb.java"

# §14.2 query block: a JDBC driver is only needed to prove the read-only surface.
# It is pinned and cached like every other managed download in this repo.
SQLITE_VERSION="3.47.1.0"
SQLITE_SHA256="4164d95347aeab42b754cabb7945b93e54f29ddb2eded967dbe979b4045cb685"
CACHE="${TOKENSAFE_CACHE_DIR:-$HOME/.tokensafe/cache}"
SQLITE_JAR="$CACHE/sqlite-jdbc-$SQLITE_VERSION.jar"
if [ ! -f "$SQLITE_JAR" ]; then
  if command -v curl >/dev/null 2>&1; then
    mkdir -p "$CACHE"
    curl -fsSL -o "$SQLITE_JAR" \
      "https://repo1.maven.org/maven2/org/xerial/sqlite-jdbc/$SQLITE_VERSION/sqlite-jdbc-$SQLITE_VERSION.jar" || rm -f "$SQLITE_JAR"
  fi
fi
if [ -f "$SQLITE_JAR" ] && echo "$SQLITE_SHA256  $SQLITE_JAR" | { command -v sha256sum >/dev/null 2>&1 && sha256sum -c - >/dev/null 2>&1 || shasum -a 256 -c - >/dev/null 2>&1; }; then
  echo "== query block enabled (sqlite-jdbc $SQLITE_VERSION)"
  CLASSPATH="$WORK/adapter-classes:$SQLITE_JAR"
  export OUMV_SELFTEST_DB="$WORK/selftest.db"
else
  echo "! sqlite-jdbc unavailable or hash mismatch: the §14.2 query block is skipped"
  CLASSPATH="$WORK/adapter-classes"
  unset OUMV_SELFTEST_DB
fi

echo "== running selftest against a temp copy of testdata/spring-app"
# §14.3: the selftest proves an allowlisted command runs and anything else is
# refused, so one inert command is admitted for the whole child process.
# The deployment gate is fail-closed (an unset tier is production-like), so the
# launcher marker names the dev tier for the sidecars this selftest spawns.
TOKENSAFE_OUMV_AUTOMOUNT="1" \
  TOKENSAFE_OUMV_BUILD_ALLOWLIST="echo allowlisted-build,sleep 2" \
  java -cp "$CLASSPATH" dev.tokensafe.oumv.Selftest \
  "$WORK/app" "$WORK/plain/Probe.java" "$SRC/OumvSpring.java"

echo "== deployment gate: production without a token refuses to start (P0-5)"
if ( env -u TOKENSAFE_OUMV_AUTH_TOKEN -u OUMV_TOKEN APP_ENV=production \
      java -cp "$CLASSPATH" dev.tokensafe.oumv.OumvSpring --root "$WORK/app" --stdio </dev/null \
      >/dev/null 2>"$WORK/gate.err" ); then
  echo "✗ the sidecar started in production without a token"
  exit 1
fi
case "$(cat "$WORK/gate.err")" in
  *"refusing to start"*) echo "  ✓ production without a token exits non-zero" ;;
  *) echo "✗ unexpected refusal output:"; cat "$WORK/gate.err"; exit 1 ;;
esac

echo
echo "fixture copy was discarded: $WORK"

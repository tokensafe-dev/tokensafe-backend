#!/usr/bin/env bash
#
# Direct self-test for the OUMV PHP sidecar (spec §4/§5), no Composer, no PHPUnit.
#
#   ./selftest.sh            (uses $PHP, then /opt/homebrew/bin/php, then /usr/local/bin/php)
#
# What it proves:
#   1. the adapter and every fixture parse (`php -l`);
#   2. handshake / observe L0-L4 / getSource / applyEdit (patch, symbol, create,
#      delete, rename, OCC, guards) over stdio, against a throw-away copy of the
#      Laravel fixture — selftest.php;
#   3. Symfony #[Route] attribute discovery and L2/L3 resolution — selftest.php
#      in scan mode;
#   4. the HTTP binding (POST /__oumv/rpc, batch, OPTIONS, 405, 415, 401/200 with
#      a token) through PHP's built-in server;
#   5. the cross-site guard: foreign / `null` Origin refused (POST + preflight),
#      loopback and allowlisted origins reflected, DNS-rebound Host refused
#      without a token and accepted with one.

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ADAPTER="$HERE/bin/oumv-php"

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

echo "▸ php: $("$PHP" -r 'echo PHP_VERSION;') ($PHP)"
echo "▸ lint: adapter and fixtures"
"$PHP" -l "$ADAPTER" >/dev/null
while IFS= read -r -d '' file; do
  "$PHP" -l "$file" >/dev/null
done < <(find "$HERE/testdata" -name '*.php' -print0)

TMP="$(mktemp -d "${TMPDIR:-/tmp}/oumv-php-selftest.XXXXXX")"
SERVER_PIDS=()
kill_tree() {
  local pid="$1"
  local child
  for child in $(pgrep -P "$pid" 2>/dev/null || true); do
    kill_tree "$child"
  done
  kill "$pid" 2>/dev/null || true
}
cleanup() {
  for pid in "${SERVER_PIDS[@]:-}"; do
    if [ -n "$pid" ]; then
      kill_tree "$pid"
      wait "$pid" 2>/dev/null || true
    fi
  done
  for child in $(pgrep -P "$$" 2>/dev/null || true); do
    kill_tree "$child"
  done
  rm -rf "$TMP"
}
trap cleanup EXIT

cp -R "$HERE/testdata/laravel-app" "$TMP/laravel"
cp -R "$HERE/testdata/symfony-app" "$TMP/symfony"
cp "$HERE/testdata/plain/probe.php" "$TMP/laravel/plain-probe.php"

echo
echo "▸ 1/3 stdio: handshake, observe, getSource, applyEdit, verify, understand (Laravel fixture)"
# The deployment gate is fail-closed (an unset tier is production-like), so the
# launcher marker names the dev tier for the sidecars this selftest spawns.
TOKENSAFE_OUMV_AUTOMOUNT="1" \
TOKENSAFE_OUMV_BUILD_ALLOWLIST="echo allowlisted-build,sleep 5" \
  "$PHP" "$HERE/selftest.php" "$TMP/laravel" "$ADAPTER"

echo
echo "▸ 2/3 static scan: Symfony #[Route] attributes"
TOKENSAFE_OUMV_AUTOMOUNT="1" \
TOKENSAFE_OUMV_BUILD_ALLOWLIST="echo allowlisted-build,sleep 5" \
  "$PHP" "$HERE/selftest.php" "$TMP/symfony" "$ADAPTER" --symfony

echo
echo "▸ 3/3 HTTP: php -S router binding"
PORT=$(( 18400 + (RANDOM % 400) ))
TOKEN_PORT=$(( PORT + 1 ))
BASE="http://127.0.0.1:${PORT}/__oumv/rpc"

# The allowlists come from the environment here, which also proves the env path.
TOKENSAFE_OUMV_AUTOMOUNT="1" \
OUMV_ALLOWED_ORIGINS="https://allowed.example.test" OUMV_ALLOWED_HOSTS="dev.example.test" \
  "$PHP" -S "127.0.0.1:${PORT}" "$ADAPTER" --root "$TMP/laravel" >"$TMP/http.log" 2>&1 &
SERVER_PIDS+=("$!")
"$PHP" -S "127.0.0.1:${TOKEN_PORT}" "$ADAPTER" --root "$TMP/laravel" --token selftest-token >"$TMP/http-token.log" 2>&1 &
SERVER_PIDS+=("$!")

ready=0
for _ in $(seq 1 50); do
  if curl -fsS "http://127.0.0.1:${PORT}/__oumv/health" >/dev/null 2>&1 \
     && curl -fsS "http://127.0.0.1:${TOKEN_PORT}/__oumv/health" >/dev/null 2>&1; then
    ready=1
    break
  fi
  sleep 0.1
done
if [ "$ready" -ne 1 ]; then
  echo "  FAIL the built-in server did not start" >&2
  cat "$TMP/http.log" >&2 || true
  exit 1
fi

http_failures=0
http_check() {
  local name="$1" expected="$2" actual="$3"
  if [ "$expected" = "$actual" ]; then
    echo "  ok   $name"
  else
    echo "  FAIL $name — expected '$expected', got '$actual'"
    http_failures=$(( http_failures + 1 ))
  fi
}

RPC_BODY='{"jsonrpc":"2.0","id":1,"method":"oumv/handshake","params":{"protocolVersion":"1.4.0"}}'
response="$(curl -sS -X POST "$BASE" -H 'Content-Type: application/json' -d "$RPC_BODY")"
http_check "HTTP handshake returns protocolVersion 1.11.0" "1.11.0" \
  "$(printf '%s' "$response" | "$PHP" -r '$d=json_decode(stream_get_contents(STDIN),true); echo $d["result"]["protocolVersion"] ?? "missing";')"

batch='[{"jsonrpc":"2.0","id":"a","method":"oumv/observe","params":{"level":"L0"}},{"jsonrpc":"2.0","method":"oumv/observe","params":{"level":"L0"}}]'
batch_count="$(curl -sS -X POST "$BASE" -H 'Content-Type: application/json' -d "$batch" \
  | "$PHP" -r '$d=json_decode(stream_get_contents(STDIN),true); echo is_array($d) ? count($d) : "not-array";')"
http_check "HTTP batch returns one entry and drops the notification" "1" "$batch_count"

http_check "HTTP GET is 405" "405" "$(curl -s -o /dev/null -w '%{http_code}' "$BASE")"
http_check "HTTP OPTIONS is 204" "204" "$(curl -s -o /dev/null -w '%{http_code}' -X OPTIONS "$BASE")"
http_check "HTTP wrong Content-Type is 415" "415" \
  "$(curl -s -o /dev/null -w '%{http_code}' -X POST "$BASE" -H 'Content-Type: text/plain' -d '{}')"
http_check "HTTP malformed JSON answers 200 with -32700" "-32700" \
  "$(curl -sS -X POST "$BASE" -H 'Content-Type: application/json' -d '{oops' \
     | "$PHP" -r '$d=json_decode(stream_get_contents(STDIN),true); echo $d["error"]["code"] ?? "missing";')"

TOKEN_BASE="http://127.0.0.1:${TOKEN_PORT}/__oumv/rpc"
http_check "token server rejects an unauthenticated call with 401" "401" \
  "$(curl -s -o /dev/null -w '%{http_code}' -X POST "$TOKEN_BASE" -H 'Content-Type: application/json' -d "$RPC_BODY")"
http_check "token server accepts a bearer token" "200" \
  "$(curl -s -o /dev/null -w '%{http_code}' -X POST "$TOKEN_BASE" -H 'Content-Type: application/json' \
     -H 'Authorization: Bearer selftest-token' -d "$RPC_BODY")"
http_check "token server accepts X-OUMV-Session-Token" "200" \
  "$(curl -s -o /dev/null -w '%{http_code}' -X POST "$TOKEN_BASE" -H 'Content-Type: application/json' \
     -H 'X-OUMV-Session-Token: selftest-token' -d "$RPC_BODY")"

# --- cross-site guard (Origin / Host / CORS) ---------------------------------
status_of() { curl -s -o /dev/null -w '%{http_code}' "$@"; }
acao_of() {
  curl -s -o /dev/null -D - "$@" | tr -d '\r' \
    | awk -F': ' 'tolower($1)=="access-control-allow-origin"{print $2}'
}
vary_of() {
  curl -s -o /dev/null -D - "$@" | tr -d '\r' | awk -F': ' 'tolower($1)=="vary"{print $2}'
}
post_args=(-X POST "$BASE" -H 'Content-Type: application/json' -d "$RPC_BODY")
preflight_args=(-X OPTIONS "$BASE" -H 'Access-Control-Request-Method: POST')

http_check "foreign Origin POST is 403" "403" "$(status_of "${post_args[@]}" -H 'Origin: https://evil.example')"
http_check "foreign Origin POST has no CORS header" "" "$(acao_of "${post_args[@]}" -H 'Origin: https://evil.example')"
http_check "foreign Origin preflight is 403" "403" "$(status_of "${preflight_args[@]}" -H 'Origin: https://evil.example')"
http_check "foreign Origin preflight has no CORS header" "" "$(acao_of "${preflight_args[@]}" -H 'Origin: https://evil.example')"
http_check "foreign Origin refusal reason is origin_not_allowed" "origin_not_allowed" \
  "$(curl -sS "${post_args[@]}" -H 'Origin: https://evil.example' \
     | "$PHP" -r '$d=json_decode(stream_get_contents(STDIN),true); echo $d["error"]["data"]["reason"] ?? "missing";')"
http_check "Origin: null is 403" "403" "$(status_of "${post_args[@]}" -H 'Origin: null')"
http_check "Origin localhost.evil.example is 403" "403" "$(status_of "${post_args[@]}" -H 'Origin: http://localhost.evil.example')"
for origin in "http://localhost:5173" "http://127.0.0.1:3000" "https://app.localhost" "http://[::1]:8080"; do
  http_check "loopback Origin $origin POST is 200" "200" "$(status_of "${post_args[@]}" -H "Origin: $origin")"
  http_check "loopback Origin $origin is reflected" "$origin" "$(acao_of "${post_args[@]}" -H "Origin: $origin")"
done
http_check "loopback Origin preflight is 204" "204" "$(status_of "${preflight_args[@]}" -H 'Origin: http://localhost:5173')"
http_check "loopback preflight reflects the origin" "http://localhost:5173" \
  "$(acao_of "${preflight_args[@]}" -H 'Origin: http://localhost:5173')"
http_check "loopback preflight sends Vary: Origin" "Origin" "$(vary_of "${preflight_args[@]}" -H 'Origin: http://localhost:5173')"
http_check "no-Origin POST is 200" "200" "$(status_of "${post_args[@]}")"
http_check "no-Origin POST has no CORS header" "" "$(acao_of "${post_args[@]}")"
http_check "allowlisted Origin (env) POST is 200" "200" "$(status_of "${post_args[@]}" -H 'Origin: https://allowed.example.test')"
http_check "allowlisted Origin is reflected" "https://allowed.example.test" \
  "$(acao_of "${post_args[@]}" -H 'Origin: https://allowed.example.test')"
http_check "Host: evil.example without a token is 403" "403" "$(status_of "${post_args[@]}" -H 'Host: evil.example')"
http_check "Host refusal reason is host_not_allowed" "host_not_allowed" \
  "$(curl -sS "${post_args[@]}" -H 'Host: evil.example' \
     | "$PHP" -r '$d=json_decode(stream_get_contents(STDIN),true); echo $d["error"]["data"]["reason"] ?? "missing";')"
http_check "Host: evil.example on /__oumv/health is 403" "403" \
  "$(status_of "http://127.0.0.1:${PORT}/__oumv/health" -H 'Host: evil.example')"
http_check "allowlisted Host (env) is 200" "200" "$(status_of "${post_args[@]}" -H "Host: dev.example.test:${PORT}")"
http_check "Host: localhost is 200" "200" "$(status_of "${post_args[@]}" -H "Host: localhost:${PORT}")"
http_check "Host: evil.example with a token is 200" "200" \
  "$(status_of -X POST "$TOKEN_BASE" -H 'Content-Type: application/json' -H 'Host: evil.example' \
     -H 'X-OUMV-Session-Token: selftest-token' -d "$RPC_BODY")"
http_check "foreign Origin is 403 even with a token" "403" \
  "$(status_of -X POST "$TOKEN_BASE" -H 'Content-Type: application/json' -H 'Origin: https://evil.example' \
     -H 'X-OUMV-Session-Token: selftest-token' -d "$RPC_BODY")"
http_check "empty Host without a token is 403" "403" \
  "$(status_of "${post_args[@]}" -H 'Host:')"

if [ "$http_failures" -ne 0 ]; then
  echo "HTTP transport: ${http_failures} failure(s)" >&2
  exit 1
fi

echo
echo "▸ Laravel dry-run middleware: disabled in production/staging without opt-in"
APP_ENV=production "$PHP" -r '
  namespace Illuminate\Http { class Request { public function header($k, $d = "") { return "1"; } } }
  namespace {
    require "'"$HERE"'/laravel/OumvSandbox.php";
    $sb = new \App\Http\Middleware\OumvSandbox();
    $m = new \ReflectionMethod($sb, "isDryRun");
    $m->setAccessible(true);
    if ($m->invoke($sb, new \Illuminate\Http\Request()) !== false) { exit(1); }
    putenv("TOKENSAFE_OUMV_ALLOW_DRY_RUN=1");
    if ($m->invoke($sb, new \Illuminate\Http\Request()) !== true) { exit(2); }
  }
'
echo "  ✓ production disables X-TokenSafe-Dry-Run unless TOKENSAFE_OUMV_ALLOW_DRY_RUN=1"

echo
echo "▸ deployment gate: production without a token refuses to start (P0-5)"
if ( env -u TOKENSAFE_OUMV_AUTH_TOKEN -u OUMV_TOKEN APP_ENV=production \
      "$PHP" "$ADAPTER" --root "$TMP/laravel" --stdio </dev/null >/dev/null 2>"$TMP/gate.err" ); then
  echo "✗ the sidecar started in production without a token" >&2
  exit 1
fi
case "$(cat "$TMP/gate.err")" in
  *"refusing to start"*) echo "  ✓ production without a token exits non-zero" ;;
  *) echo "✗ unexpected refusal output:" >&2; cat "$TMP/gate.err" >&2; exit 1 ;;
esac

echo
echo "✓ selftest passed"

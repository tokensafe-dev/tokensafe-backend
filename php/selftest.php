#!/usr/bin/env php
<?php

/**
 * Direct assertions for the OUMV PHP sidecar (no Composer, no test framework).
 *
 *   php php/selftest.php <workspace-copy> [adapter-path]
 *
 * The workspace is a throw-away copy of `testdata/laravel-app`; the script
 * mutates it on purpose (patches, OCC, delete, rename) and asserts on the wire
 * results plus the bytes left on disk. Run it through `selftest.sh`, which makes
 * the copy.
 */

declare(strict_types=1);

$root = $argv[1] ?? '';
$adapter = $argv[2] ?? (__DIR__ . '/bin/oumv-php');
$phpBinary = PHP_BINARY;
$failures = 0;
$checks = 0;

if ($root === '' || !is_dir($root)) {
    fwrite(STDERR, "usage: php selftest.php <workspace-copy> [adapter-path]\n");
    exit(2);
}
if (!is_file($adapter)) {
    fwrite(STDERR, "adapter not found: {$adapter}\n");
    exit(2);
}

$descriptors = [0 => ['pipe', 'r'], 1 => ['pipe', 'w'], 2 => ['pipe', 'w']];
$process = proc_open([$phpBinary, $adapter, '--root', $root, '--stdio'], $descriptors, $pipes);
if (!is_resource($process)) {
    fwrite(STDERR, "cannot start the adapter\n");
    exit(2);
}

$stderrPath = sys_get_temp_dir() . '/oumv-selftest-' . getmypid() . '.err';
$stderrSink = fopen($stderrPath, 'w');

$rpcSessionId = null;

function rpc(string $method, array $params = []): array
{
    // Wire 1.11.0: a metered runtime requires the handshake session on every call.
    global $pipes, $rpcSessionId;
    if ($method !== 'oumv/handshake' && $method !== 'oumv/disconnect' && !array_key_exists('sessionId', $params)) {
        if ($rpcSessionId === null) {
            $handshake = rpcRaw('oumv/handshake', []);
            $rpcSessionId = (string) ($handshake['result']['sessionId'] ?? '');
        }
        if ($rpcSessionId !== '') {
            $params['sessionId'] = $rpcSessionId;
        }
    }
    return rpcRaw($method, $params);
}

function rpcSession(): string
{
    global $rpcSessionId;
    return (string) $rpcSessionId;
}

function rpcRaw(string $method, array $params = []): array
{
    global $pipes;
    static $id = 0;
    $request = ['jsonrpc' => '2.0', 'id' => ++$id, 'method' => $method, 'params' => $params];
    fwrite($pipes[0], json_encode($request, JSON_UNESCAPED_SLASHES) . "\n");
    fflush($pipes[0]);

    $read = [$pipes[1]];
    $write = null;
    $except = null;
    if (@stream_select($read, $write, $except, 20) !== 1) {
        return ['jsonrpc' => '2.0', 'id' => $id, 'error' => ['code' => 0, 'message' => 'timeout waiting for the adapter']];
    }
    $line = fgets($pipes[1]);
    if ($line === false) {
        return ['jsonrpc' => '2.0', 'id' => $id, 'error' => ['code' => 0, 'message' => 'adapter closed stdout']];
    }
    $decoded = json_decode(trim($line), true);
    return is_array($decoded) ? $decoded : ['jsonrpc' => '2.0', 'id' => $id, 'error' => ['code' => 0, 'message' => 'unparseable response: ' . $line]];
}

/**
 * Sends a frame without waiting for its reply (the reply is collected with
 * rpcReceiveIds). Used to prove a cancel is serviced while a build is running.
 */
function rpcSend(string $method, array $params = []): int
{
    global $pipes, $rpcSessionId;
    static $id = 100000;
    if ($method !== 'oumv/handshake' && $method !== 'oumv/disconnect'
        && !array_key_exists('sessionId', $params) && $rpcSessionId !== null && $rpcSessionId !== '') {
        $params['sessionId'] = $rpcSessionId;
    }
    $request = ['jsonrpc' => '2.0', 'id' => ++$id, 'method' => $method, 'params' => $params];
    fwrite($pipes[0], json_encode($request, JSON_UNESCAPED_SLASHES) . "\n");
    fflush($pipes[0]);
    return $id;
}

/** Reads frames until every wanted id arrived (other frames are ignored). */
function rpcReceiveIds(array $wanted, float $timeout = 5.0): array
{
    global $pipes;
    $frames = [];
    $wanted = array_flip($wanted);
    $deadline = microtime(true) + $timeout;
    while (count($frames) < count($wanted) && microtime(true) < $deadline) {
        $read = [$pipes[1]];
        $write = null;
        $except = null;
        $remaining = max(0.001, $deadline - microtime(true));
        $seconds = (int) floor($remaining);
        $micros = (int) (($remaining - $seconds) * 1000000);
        if (@stream_select($read, $write, $except, $seconds, $micros) !== 1) {
            continue;
        }
        $line = fgets($pipes[1]);
        if ($line === false) {
            break;
        }
        $decoded = json_decode(trim($line), true);
        if (is_array($decoded) && isset($decoded['id']) && isset($wanted[$decoded['id']])) {
            $frames[$decoded['id']] = $decoded;
        }
    }
    return $frames;
}

function check(string $name, bool $condition, string $detail = ''): void
{
    global $failures, $checks;
    $checks++;
    if ($condition) {
        fwrite(STDOUT, "  ok   {$name}\n");
        return;
    }
    $failures++;
    fwrite(STDOUT, "  FAIL {$name}" . ($detail !== '' ? ' — ' . $detail : '') . "\n");
}

function result(array $response): array
{
    return is_array($response['result'] ?? null) ? $response['result'] : [];
}

function errorCode(array $response): int
{
    return (int) ($response['error']['code'] ?? 0);
}

function errorData(array $response): array
{
    $data = $response['error']['data'] ?? [];
    return is_array($data) ? $data : [];
}

function occ(string $bytes): string
{
    return 'sha256:' . hash('sha256', $bytes);
}

function writeProbe(string $relative, string $content): void
{
    global $root;
    $path = $root . '/' . $relative;
    if (!is_dir(dirname($path))) {
        mkdir(dirname($path), 0755, true);
    }
    file_put_contents($path, $content);
}

function readProbe(string $relative): string
{
    global $root;
    $path = $root . '/' . $relative;
    return is_file($path) ? (string) file_get_contents($path) : '';
}

function finish(): void
{
    global $pipes, $process, $stderrSink, $checks, $failures, $stderrPath;
    fclose($pipes[0]);
    fclose($pipes[1]);
    fclose($stderrSink);
    $exitCode = proc_close($process);
    check('adapter exits cleanly after EOF', $exitCode === 0, (string) $exitCode);
    fwrite(STDOUT, "\n{$checks} checks, {$failures} failure(s)\n");
    if ($failures > 0) {
        fwrite(STDERR, 'adapter stderr: ' . (string) @file_get_contents($stderrPath) . "\n");
    }
    @unlink($stderrPath);
    exit($failures === 0 ? 0 : 1);
}

// --- Symfony attribute routing (scan-only mode) ---------------------------

if (($argv[3] ?? '') === '--symfony') {
    $hs = result(rpc('oumv/handshake', ['protocolVersion' => '1.4.0']));
    check('symfony: handshake serves the backend profile', ($hs['profile'] ?? '') === 'backend');
    $l0 = result(rpc('oumv/observe', ['level' => 'L0']));
    check('symfony: framework detected from composer.json', ($l0['data']['framework'] ?? '') === 'symfony', (string) ($l0['data']['framework'] ?? ''));
    $l1 = result(rpc('oumv/observe', ['level' => 'L1']));
    $routes = [];
    foreach (($l1['data']['routes'] ?? []) as $route) {
        $routes[$route['method'] . ' ' . $route['path']] = $route['handlerName'];
    }
    check('symfony: 9 attribute routes discovered', count($routes) === 9, (string) count($routes));
    $expected = [
        'GET /blog' => 'BlogController#index',
        'GET /blog/{slug}' => 'BlogController#show',
        'POST /blog' => 'BlogController#create',
        'PUT /blog/{id}' => 'BlogController#update',
        'PATCH /blog/{id}' => 'BlogController#update',
        'DELETE /blog/{id}' => 'BlogController#delete',
        'GET /health' => 'HealthController#show',
        'GET /health/deep' => 'HealthController#deep',
        'HEAD /health/deep' => 'HealthController#deep',
    ];
    foreach ($expected as $key => $handler) {
        check('symfony: ' . $key . ' -> ' . $handler, ($routes[$key] ?? 'missing') === $handler, (string) ($routes[$key] ?? 'missing'));
    }
    $l2 = result(rpc('oumv/observe', ['level' => 'L2', 'target' => 'GET /blog/{slug}']));
    check('symfony: L2 carries the attribute route name', ($l2['data']['routeName'] ?? '') === 'blog_show', (string) ($l2['data']['routeName'] ?? ''));
    check('symfony: L2 reports static evidence', ($l2['data']['evidence']['provenance'] ?? '') === 'static');
    $l3 = result(rpc('oumv/observe', ['level' => 'L3', 'target' => 'GET /blog']));
    check('symfony: L3 resolves class+method source', ($l3['data']['symbol'] ?? '') === 'BlogController#index' && str_contains((string) ($l3['data']['source'] ?? ''), 'public function index'));
    check('symfony: L3 keeps the whole-file OCC version', preg_match('/^sha256:[0-9a-f]{64}$/', (string) ($l3['data']['version'] ?? '')) === 1);
    finish();
}

// --- handshake -------------------------------------------------------------

$handshake = rpc('oumv/handshake', ['protocolVersion' => '1.0.0']);
$hs = result($handshake);
check('handshake returns result', isset($handshake['result']));
check('handshake protocolVersion is 1.11.0', ($hs['protocolVersion'] ?? '') === '1.11.0', (string) ($hs['protocolVersion'] ?? ''));
check('handshake runtimeInfo carries workspaceRoot', ($hs['runtimeInfo']['workspaceRoot'] ?? '') !== '', (string) ($hs['runtimeInfo']['workspaceRoot'] ?? ''));
check('handshake profile is backend', ($hs['profile'] ?? '') === 'backend');
check('handshake names runtimeInfo', ($hs['runtimeInfo']['name'] ?? '') === 'oumv-php' && ($hs['runtimeInfo']['version'] ?? '') !== '');
check('handshake issues sessionId', is_string($hs['sessionId'] ?? null) && str_starts_with((string) $hs['sessionId'], 'sess-'));
check('handshake advertises L0-L3 only', ($hs['capabilities']['observe']['levels'] ?? []) === ['L0', 'L1', 'L2', 'L3']);
check('handshake does not advertise causality', ($hs['capabilities']['understand']['causality'] ?? true) === false);
check('handshake advertises OCC + syntaxGuard', ($hs['capabilities']['mutate']['occ'] ?? false) === true && ($hs['capabilities']['mutate']['syntaxGuard'] ?? false) === true);
check('handshake advertises mutate.inlineVerify', ($hs['capabilities']['mutate']['inlineVerify'] ?? false) === true);
check('handshake accepts a 1.6.0 client', (result(rpc('oumv/handshake', ['protocolVersion' => '1.6.0']))['protocolVersion'] ?? '') === '1.11.0');

$badVersion = rpc('oumv/handshake', ['protocolVersion' => '9.9.9']);
check('handshake rejects MAJOR 9 with -32006', errorCode($badVersion) === -32006, (string) errorCode($badVersion));
check('handshake rejects MINOR 12 with -32006', errorCode(rpc('oumv/handshake', ['protocolVersion' => '1.12.0'])) === -32006);
$narrowed = result(rpc('oumv/handshake', ['protocolVersion' => '1.1.0', 'requestedCapabilities' => ['observe' => ['levels' => ['L1', 'L2'], 'formats' => ['json']]]]));
check('handshake narrows requested observe levels', ($narrowed['capabilities']['observe']['levels'] ?? []) === ['L1', 'L2']);

// --- guards and error codes ------------------------------------------------

// §3.2 (wire 1.9.0): a session that asked for a budget of three refuses the fourth.
$limited = result(rpc('oumv/handshake', ['protocolVersion' => '1.10.0', 'rateLimitRequests' => 3]));
check('handshake advertises sessions.rateLimit', ($limited['capabilities']['sessions']['rateLimit'] ?? false) === true);
check('handshake grants the requested budget', (int) ($limited['rateLimit']['requests'] ?? 0) === 3, (string) ($limited['rateLimit']['requests'] ?? ''));
$limitedSession = (string) ($limited['sessionId'] ?? '');
for ($i = 0; $i < 3; $i++) {
    check('observe within the granted budget', errorCode(rpc('oumv/observe', ['level' => 'L0', 'sessionId' => $limitedSession])) === 0);
}
$refused = rpc('oumv/observe', ['level' => 'L0', 'sessionId' => $limitedSession]);
check('the fourth request is -32012', errorCode($refused) === -32012, (string) errorCode($refused));
check('the refusal reason is rate_limited', ($refused['error']['data']['reason'] ?? '') === 'rate_limited');
check('the refusal carries a positive retryAfterMs', (int) ($refused['error']['data']['retryAfterMs'] ?? 0) > 0);

check('unknown session is -32011', errorCode(rpc('oumv/observe', ['level' => 'L1', 'sessionId' => 'sess-unknown'])) === -32011);
check('unknown method is -32601', errorCode(rpc('oumv/nonexistentMethod')) === -32601);
check('unknown observe level is -32006', errorCode(rpc('oumv/observe', ['level' => 'L9'])) === -32006);
check('L2 without target is -32602', errorCode(rpc('oumv/observe', ['level' => 'L2'])) === -32602);
check('L3 without target is -32602', errorCode(rpc('oumv/observe', ['level' => 'L3'])) === -32602);
check('L2 unknown target is -32009', errorCode(rpc('oumv/observe', ['level' => 'L2', 'target' => 'GET /nope'])) === -32009);
check('unknown understand query is -32006', errorCode(rpc('oumv/understand', ['query' => 'vibes', 'target' => 'GET /users'])) === -32006);

// --- observe L0/L1 ---------------------------------------------------------

$l0 = result(rpc('oumv/observe', ['level' => 'L0']));
$l0data = $l0['data'] ?? [];
check('L0 carries the required pulse fields', isset($l0data['status'], $l0data['uptimeSeconds'], $l0data['activeRoutes'], $l0data['errorCount1m'], $l0data['framework']));
check('L0 detects the laravel framework', ($l0data['framework'] ?? '') === 'laravel', (string) ($l0data['framework'] ?? ''));
$routeCount = (int) ($l0data['activeRoutes'] ?? 0);
// 27 = 26 routes/*.php routes + POST /__oumv_sandbox_probe, the closure registered in
// bootstrap/app.php's `then` hook for the verify-sandbox-rolls-back certification case.
check('L0 counts 27 detected routes', $routeCount === 27, (string) $routeCount);

$l1 = result(rpc('oumv/observe', ['level' => 'L1']));
$routes = $l1['data']['routes'] ?? [];
$byKey = [];
foreach ($routes as $route) {
    $byKey[$route['method'] . ' ' . $route['path']] = $route['handlerName'];
}
check('L1 exposes 27 routes', count($routes) === 27, (string) count($routes));
check('L1 lists the bootstrap sandbox probe POST /__oumv_sandbox_probe', ($byKey['POST /__oumv_sandbox_probe'] ?? '') === '{closure}');
check('L1 resolves the group prefix /admin/stats', ($byKey['GET /admin/stats'] ?? '') === 'UserController#stats');
check('L1 resolves controller-group strings /admin/profile', ($byKey['GET /admin/profile'] ?? '') === 'UserController#profile');
check('L1 expands apiResource /orders', ($byKey['GET /orders'] ?? '') === 'OrderController#index' && ($byKey['DELETE /orders/{order}'] ?? '') === 'OrderController#destroy');
check('L1 expands resource /photos', ($byKey['GET /photos/create'] ?? '') === 'PhotoController#create' && ($byKey['GET /photos/{photo}/edit'] ?? '') === 'PhotoController#edit');
check('L1 normalizes the optional parameter /users/{id}', ($byKey['GET /users/{id}'] ?? '') === 'UserController#show');
check('L1 keeps the closure route', ($byKey['GET /'] ?? '') === '{closure}');
check('L1 reports middlewares as an array', is_array($routes[0]['middlewares'] ?? null));

$page1 = result(rpc('oumv/observe', ['level' => 'L1', 'limit' => 5]));
check('L1 limit sets hasMore', ($page1['data']['hasMore'] ?? null) === true);
check('L1 limit sets nextCursor', is_string($page1['data']['nextCursor'] ?? null));
$page2 = result(rpc('oumv/observe', ['level' => 'L1', 'limit' => 5, 'cursor' => (string) ($page1['data']['nextCursor'] ?? '')]));
check('L1 cursor advances the page', ($page2['data']['routes'][0]['path'] ?? '') !== ($page1['data']['routes'][0]['path'] ?? ''));

// --- observe L2/L3 ---------------------------------------------------------

$l2 = result(rpc('oumv/observe', ['level' => 'L2', 'target' => 'GET /health']));
check('L2 echoes the target', ($l2['data']['target'] ?? '') === 'GET /health');
check('L2 reports method/path/handler', ($l2['data']['method'] ?? '') === 'GET' && ($l2['data']['path'] ?? '') === '/health' && ($l2['data']['handlerName'] ?? '') === 'HealthController#show');
check('L2 carries static evidence', ($l2['data']['evidence']['provenance'] ?? '') === 'static');
check('L2 resolves the handler file', ($l2['data']['sourceLocation']['filePath'] ?? '') === 'app/Http/Controllers/HealthController.php');

$l3 = result(rpc('oumv/observe', ['level' => 'L3', 'target' => 'GET /health']));
$healthSource = readProbe('app/Http/Controllers/HealthController.php');
check('L3 symbol names the handler', ($l3['data']['symbol'] ?? '') === 'HealthController#show');
check('L3 source is the handler body', str_contains((string) ($l3['data']['source'] ?? ''), 'return response()->json(['));
check('L3 version hashes the whole file', ($l3['data']['version'] ?? '') === occ($healthSource));
check('L3 startLine/endLine are handler lines', ($l3['data']['startLine'] ?? 0) > 0 && ($l3['data']['endLine'] ?? 0) >= ($l3['data']['startLine'] ?? 0));

$l3file = result(rpc('oumv/observe', ['level' => 'L3', 'target' => 'app/Http/Controllers/UserController.php#index']));
check('L3 file#symbol returns that method', str_contains((string) ($l3file['data']['source'] ?? ''), 'public function index()'));
check('L3 file#symbol reports the symbol', ($l3file['data']['symbol'] ?? '') === 'index');

// --- getSource -------------------------------------------------------------

$probePath = 'conformance/edit-target.php';
$probeOriginal = readProbe($probePath);
$source = result(rpc('oumv/getSource', ['path' => $probePath]));
check('getSource returns source', ($source['source'] ?? '') === $probeOriginal, json_encode($source['source'] ?? null));
check('getSource returns the whole-file sha256', ($source['version'] ?? '') === occ($probeOriginal));
check('getSource startLine is 1-based inclusive', ($source['startLine'] ?? 0) === 1 && ($source['endLine'] ?? 0) === 4);

$window = result(rpc('oumv/getSource', ['path' => $probePath, 'startLine' => 3, 'endLine' => 3]));
check('getSource window returns the requested lines', ($window['source'] ?? '') === '$value = 41;', json_encode($window['source'] ?? null));
check('getSource window keeps the whole-file version', ($window['version'] ?? '') === occ($probeOriginal));
$clamped = result(rpc('oumv/getSource', ['path' => $probePath, 'startLine' => 2, 'endLine' => 999]));
check('getSource clamps an endLine past EOF', ($clamped['endLine'] ?? 0) === 4);

$dedup = result(rpc('oumv/getSource', ['path' => $probePath, 'ifVersion' => occ($probeOriginal)]));
check('getSource ifVersion answers unchanged', ($dedup['unchanged'] ?? false) === true);
check('getSource ifVersion sends no source', !array_key_exists('source', $dedup));

check('getSource unknown symbol is -32009', errorCode(rpc('oumv/getSource', ['path' => $probePath, 'symbol' => 'NoSuchSymbol'])) === -32009);
check('getSource missing file is -32009', errorCode(rpc('oumv/getSource', ['path' => 'conformance/missing.php'])) === -32009);
check('getSource traversal is -32003', errorCode(rpc('oumv/getSource', ['path' => '../outside.php'])) === -32003);

// --- applyEdit: guards -----------------------------------------------------

check('applyEdit missing file is -32009', errorCode(rpc('oumv/applyEdit', ['path' => 'conformance/missing.php', 'replacement' => "<?php\n", 'expectedVersion' => occ('')])) === -32009);
check('applyEdit traversal is -32003', errorCode(rpc('oumv/applyEdit', ['path' => '../outside.php', 'replacement' => "<?php\n"])) === -32003);
check('applyEdit .env is -32003', errorCode(rpc('oumv/applyEdit', ['path' => '.env', 'replacement' => 'x'])) === -32003);
$envSymlink = $root . '/.env';
if (is_link($envSymlink) || file_exists($envSymlink)) {
    @unlink($envSymlink);
}
if (@symlink($root . '/routes/web.php', $envSymlink)) {
    check('getSource symlink named .env is -32003', errorCode(rpc('oumv/getSource', ['path' => '.env'])) === -32003);
    check('applyEdit symlink named .env is -32003', errorCode(rpc('oumv/applyEdit', ['path' => '.env', 'replacement' => 'x'])) === -32003);
    @unlink($envSymlink);
}

// --- oumv/query: adversarial SQL + cached PDO reuse ------------------------
if (extension_loaded('pdo_sqlite')) {
    $qdb = $root . '/../oumv-php-query-selftest.sqlite';
    @unlink($qdb);
    $setup = new PDO('sqlite:' . $qdb);
    $setup->setAttribute(PDO::ATTR_ERRMODE, PDO::ERRMODE_EXCEPTION);
    $setup->exec('CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)');
    $setup->exec("INSERT INTO items (id, name) VALUES (1, 'ok')");
    $setup = null;
    $qProc = proc_open([$phpBinary, $adapter, '--root', $root, '--stdio', '--db', 'sqlite:' . $qdb], $descriptors, $qPipes, null, getenv());
    check('query child starts', is_resource($qProc));
    if (is_resource($qProc)) {
        $qId = 0;
        $qRpc = static function (string $method, array $params) use ($qPipes, &$qId): array {
            $qId++;
            fwrite($qPipes[0], json_encode(['jsonrpc' => '2.0', 'id' => $qId, 'method' => $method, 'params' => $params], JSON_UNESCAPED_SLASHES) . "\n");
            fflush($qPipes[0]);
            $line = fgets($qPipes[1]);
            $decoded = is_string($line) ? json_decode(trim($line), true) : null;
            return is_array($decoded) ? $decoded : [];
        };
        $qHs = $qRpc('oumv/handshake', ['protocolVersion' => '1.11.0']);
        $qSid = (string) ($qHs['result']['sessionId'] ?? '');
        $q1 = $qRpc('oumv/query', ['sessionId' => $qSid, 'sql' => 'SELECT id, name FROM items']);
        check('query SELECT returns row', ($q1['result']['rowCount'] ?? 0) === 1);
        $q2 = $qRpc('oumv/query', ['sessionId' => $qSid, 'sql' => 'SELECT COUNT(*) FROM items']);
        check('query cached PDO second SELECT succeeds', ($q2['result']['rows'][0][0] ?? 0) == 1);
        foreach ([
            "SELECT '\\'; DROP TABLE items; --'" => 'backslash-quote escape',
            'PRAGMA query_only(0)' => 'functional PRAGMA query_only(0)',
            'PRAGMA journal_mode(WAL)' => 'functional PRAGMA journal_mode(WAL)',
            'PRAGMA cache_size = 10' => 'PRAGMA cache_size =',
            'SELECT 1 /* unclosed' => 'unclosed block comment',
            "SELECT 'unclosed" => 'unclosed string literal',
            'BEGIN' => 'BEGIN',
            'COMMIT' => 'COMMIT',
            'ROLLBACK' => 'ROLLBACK',
            'SAVEPOINT s1' => 'SAVEPOINT',
            'RELEASE s1' => 'RELEASE',
            'EXEC sp' => 'EXEC',
            'EXECUTE sp' => 'EXECUTE',
            'LOAD DATA' => 'LOAD',
            'IMPORT x' => 'IMPORT',
            "SELECT 1 /*!50000 INTO OUTFILE '/tmp/x' */" => 'MySQL conditional comment',
            "SELECT /* /* */ ' */ ; DROP TABLE items; -- '" => 'nested block comment',
            "WITH a AS (SELECT $$'$$), b AS (DELETE FROM items RETURNING *) SELECT * FROM b" => 'PG dollar quote',
            "SELECT \$tag\$hello\$tag\$" => 'PG tagged dollar quote',
            "SELECT 1 # ' \n DROP TABLE items -- '" => 'MySQL hash comment',
            "SELECT 'x\\' ' DROP TABLE items -- '" => 'MySQL backslash quote',
            "SELECT pg_read_file('/etc/passwd')" => 'pg_read_file',
            "SELECT dblink('host=evil', 'SELECT 1')" => 'dblink',
            "SELECT set_config('search_path', 'public', false)" => 'set_config',
            'SELECT 1--1; DROP TABLE items' => 'MySQL arithmetic double dash',
            'SELECT "a\\"" ; DROP TABLE items -- "' => 'MySQL backslash in double quotes',
            "SELECT 1 -- x\r; DROP TABLE items" => 'PG comment ended by CR',
            "SELECT 1 AS [']; DROP TABLE items; --']" => 'quote inside a bracket identifier',
            "SELECT 1 AS [a]]']; DROP TABLE items; --'" => 'escaped bracket identifier',
            'SELECT 1 AS [-- ]; DROP TABLE items' => 'comment inside a bracket identifier',
            "SELECT \$é\$'\$é\$; DROP TABLE items --'" => 'PG non-ASCII dollar quote',
            'SELECT 1 /*M!50000 ; DROP TABLE items */' => 'MariaDB executable comment',
            "SELECT \"pg_read_file\"('/etc/passwd')" => 'quoted function name',
            "SELECT \"set_config\" /* x */ ('a','b',true)" => 'quoted function name before a comment',
        ] as $badSql => $label) {
            $res = $qRpc('oumv/query', ['sessionId' => $qSid, 'sql' => $badSql]);
            check("query refuses {$label} with -32003", errorCode($res) === -32003);
        }
        foreach ([
            'SELECT 1;',
            "SELECT ';' AS x",
            "SELECT 'it''s; fine'",
            'SELECT "a;b" FROM t WHERE "b" IN (1)',
            "SELECT 1 -- it's a note; really\n",
            "SELECT 1 -- windows\r\n FROM t",
            'SELECT 1; -- done',
            '/* a; b */ SELECT 1',
            "SELECT 1 --\n",
            "SELECT ARRAY['a','b'][1]",
            "SELECT 'C:\\dir' AS p",
            'SELECT * FROM t WHERE id = $1',
            'WITH x AS (SELECT 1) SELECT * FROM x',
        ] as $goodSql) {
            // SQLite may still reject the statement; the guard must not.
            $res = $qRpc('oumv/query', ['sessionId' => $qSid, 'sql' => $goodSql]);
            check('query guard accepts ' . json_encode($goodSql), $res !== [] && errorCode($res) !== -32003);
        }
        fclose($qPipes[0]);
        fclose($qPipes[1]);
        fclose($qPipes[2]);
        proc_close($qProc);
    }
    @unlink($qdb);
}
check('applyEdit without expectedVersion is -32011', errorCode(rpc('oumv/applyEdit', ['path' => $probePath, 'replacement' => "<?php\n\n\$value = 1;\n"])) === -32011);
check('applyEdit stale version is -32001', errorCode(rpc('oumv/applyEdit', ['path' => $probePath, 'replacement' => "<?php\n\n\$value = 1;\n", 'expectedVersion' => 'sha256:' . str_repeat('0', 64)])) === -32001);
check('applyEdit broken code is -32002', errorCode(rpc('oumv/applyEdit', ['path' => $probePath, 'replacement' => "<?php\n\nfunction broken( {\n", 'expectedVersion' => occ($probeOriginal)])) === -32002);
check('applyEdit broken code wrote no bytes', readProbe($probePath) === $probeOriginal);
check('applyEdit unknown mode is -32006', errorCode(rpc('oumv/applyEdit', ['path' => $probePath, 'replacement' => "<?php\n", 'expectedVersion' => occ($probeOriginal), 'mode' => 'splice'])) === -32006);

// §14.3 build allowlist (selftest.sh exports one inert command for this child).
$unlistedBuild = rpc('oumv/build', ['command' => 'echo not-listed']);
check('build outside the allowlist is -32003', errorCode($unlistedBuild) === -32003, (string) errorCode($unlistedBuild));
check('build outside the allowlist reason is build_command_not_allowed', (errorData($unlistedBuild)['reason'] ?? '') === 'build_command_not_allowed');
$failingBuild = result(rpc('oumv/build', ['command' => 'false']));
check('baseline failing build reports failed', ($failingBuild['status'] ?? '') === 'failed');
$allowedBuild = result(rpc('oumv/build', ['command' => 'echo allowlisted-build']));
check('allowlisted build runs', ($allowedBuild['status'] ?? '') === 'passed');

// §3: the stdio loop itself must service a cancel while the build is running.
// Both frames are written before either answer is read; a loop that dispatched
// inline would only reach the cancel after the build finished.
$wireCancelRequest = 'op-wire-cancel-' . getmypid();
$wireBuildId = rpcSend('oumv/build', ['command' => 'sleep 5', 'requestId' => $wireCancelRequest]);
$wireCancelId = rpcSend('oumv/cancel', ['requestId' => $wireCancelRequest]);
$wireFrames = rpcReceiveIds([$wireBuildId, $wireCancelId]);
$wireCancel = $wireFrames[$wireCancelId] ?? [];
$wireBuild = $wireFrames[$wireBuildId] ?? [];
check('a cancel written during a stdio build is answered', $wireCancel !== []);
check('a cancel written during a stdio build reports cancelled=true', (bool) ($wireCancel['result']['cancelled'] ?? false));
check('a cancelled stdio build is -32008', errorCode($wireBuild) === -32008, (string) errorCode($wireBuild));
check('a cancelled stdio build reports reason=cancelled', (errorData($wireBuild)['reason'] ?? '') === 'cancelled');

// §3 (wire 1.6.0): a build is cancellable from another worker through the
// marker file (FPM processes share no memory). A helper writes the marker while
// the build runs; the child is terminated and the request answers -32008.
$cancelRequest = 'op-cancel-' . getmypid();
$cancelMarkerDir = $root . '/.tokensafe/cancel';
$cancelMarker = $cancelMarkerDir . '/' . sha1(rpcSession() . "\0" . $cancelRequest) . '.cancel';
exec(sprintf(
    '%s -r %s > /dev/null 2>&1 &',
    escapeshellarg($phpBinary),
    escapeshellarg('usleep(300000); @mkdir(' . var_export($cancelMarkerDir, true) . ', 0700, true); touch(' . var_export($cancelMarker, true) . ');')
));
$cancelledBuild = rpc('oumv/build', ['command' => 'sleep 5', 'requestId' => $cancelRequest]);
check('a cancelled build is -32008', errorCode($cancelledBuild) === -32008, (string) errorCode($cancelledBuild));
check('a cancelled build reports reason=cancelled', (errorData($cancelledBuild)['reason'] ?? '') === 'cancelled');
$finishedBuild = rpc('oumv/build', ['command' => 'echo allowlisted-build', 'requestId' => 'op-finished-' . getmypid()]);
check('a build with a requestId still completes', errorCode($finishedBuild) === 0);
$lateCancel = result(rpc('oumv/cancel', ['requestId' => 'op-finished-' . getmypid()]));
check('cancelling a finished build reports finished', ($lateCancel['finished'] ?? false) === true && ($lateCancel['cancelled'] ?? true) === false);
$unknownCancel = result(rpc('oumv/cancel', ['requestId' => 'op-unknown']));
check('cancelling an unknown id is a result', ($unknownCancel['cancelled'] ?? true) === false && ($unknownCancel['requestId'] ?? '') === 'op-unknown');
$lastCancel = result(rpc('oumv/cancel', ['target' => 'last']));
check('target last with nothing in flight is finished', ($lastCancel['cancelled'] ?? true) === false && ($lastCancel['finished'] ?? false) === true);

// §3 (wire 1.6.0), cross-process: `php -S` with PHP_CLI_SERVER_WORKERS forks
// workers that share only the workspace. The build below runs in a SECOND
// sidecar process and the cancel is answered by this one, so a registry kept in
// process memory would answer cancelled=false — the run-directory marker is the
// only thing that can bridge them.
$sidecar = static function (float $delay) use ($phpBinary, $adapter, $root, $descriptors): array {
    $command = 'sleep ' . escapeshellarg((string) $delay) . '; exec '
        . escapeshellarg($phpBinary) . ' ' . escapeshellarg($adapter)
        . ' --root ' . escapeshellarg($root) . ' --stdio';
    $process = proc_open(['/bin/sh', '-c', $command], $descriptors, $pipes);
    return [$process, $pipes];
};
$sendFrame = static function ($pipes, int $id, string $method, array $params): void {
    fwrite($pipes[0], json_encode(['jsonrpc' => '2.0', 'id' => $id, 'method' => $method, 'params' => $params], JSON_UNESCAPED_SLASHES) . "\n");
    fflush($pipes[0]);
};
$readFrame = static function ($pipes, float $timeout = 10.0): array {
    $deadline = microtime(true) + $timeout;
    $remaining = max(0.0, $deadline - microtime(true));
    $seconds = (int) floor($remaining);
    $micros = max(0, min(999999, (int) (($remaining - $seconds) * 1000000)));
    $read = [$pipes[1]];
    $write = null;
    $except = null;
    if (@stream_select($read, $write, $except, $seconds, $micros) !== 1) {
        return [];
    }
    $line = fgets($pipes[1]);
    $decoded = is_string($line) ? json_decode(trim($line), true) : null;
    return is_array($decoded) ? $decoded : [];
};
$stopSidecar = static function ($process, array $pipes): void {
    fclose($pipes[0]);
    fclose($pipes[1]);
    fclose($pipes[2]);
    proc_close($process);
};

// (a) the marker really carries the child pid, and a peer process cancels it.
$crossRequest = 'op-cross-worker-' . getmypid();
$crossMarker = $root . '/.tokensafe/run/' . sha1(rpcSession() . "\0" . $crossRequest) . '.json';
[$crossProcess, $crossPipes] = $sidecar(0.4);
$sendFrame($crossPipes, 1, 'oumv/build', [
    'command' => 'sleep 5',
    'requestId' => $crossRequest,
    'sessionId' => rpcSession(),
]);
$markerPayload = [];
$markerDeadline = microtime(true) + 5.0;
while (microtime(true) < $markerDeadline) {
    $markerPayload = is_file($crossMarker) ? (array) json_decode((string) file_get_contents($crossMarker), true) : [];
    if (($markerPayload['pid'] ?? 0) > 0) {
        break;
    }
    usleep(20000);
}
check('a build in another process leaves a run marker', $markerPayload !== []);
check('the run marker carries the child pid', (int) ($markerPayload['pid'] ?? 0) > 0, json_encode($markerPayload));
check('the run marker carries the child pgid key', array_key_exists('pgid', $markerPayload), json_encode($markerPayload));
$crossCancel = result(rpc('oumv/cancel', ['requestId' => $crossRequest]));
check('a cancel in another process answers cancelled=true', ($crossCancel['cancelled'] ?? false) === true);
$crossBuild = $readFrame($crossPipes);
check('the cancelled build in the other process is -32008', errorCode($crossBuild) === -32008, (string) errorCode($crossBuild));
check('the other process reports reason=cancelled', (errorData($crossBuild)['reason'] ?? '') === 'cancelled');
check('the run marker is removed when the build ends', !is_file($crossMarker));
$stopSidecar($crossProcess, $crossPipes);

// (b) the race the HTTP wire probe hits: the cancel frame reaches the server
// before the build frame has registered (two connections, no ordering). The
// cancel must wait for the marker instead of answering "not running".
$raceRequest = 'op-cancel-race-' . getmypid();
[$raceProcess, $racePipes] = $sidecar(0.6);
$sendFrame($racePipes, 1, 'oumv/build', [
    'command' => 'sleep 5',
    'requestId' => $raceRequest,
    'sessionId' => rpcSession(),
]);
$raceCancel = result(rpc('oumv/cancel', ['requestId' => $raceRequest]));
check('a cancel that beats the build frame still answers cancelled=true', ($raceCancel['cancelled'] ?? false) === true);
$raceBuild = $readFrame($racePipes);
check('the late-registered build is still cancelled', errorCode($raceBuild) === -32008 && (errorData($raceBuild)['reason'] ?? '') === 'cancelled', json_encode($raceBuild));
$stopSidecar($raceProcess, $racePipes);

// §4.3 OCC atomicity: two writers based on one version must not both succeed.
// Two adapter processes share only the workspace, so this exercises the flock.
$concurrencyPath = 'concurrency-probe.php';
$concurrencyOriginal = "<?php\n\n\$value = 1;\n";
file_put_contents($root . '/' . $concurrencyPath, $concurrencyOriginal);
$concurrencyVersion = 'sha256:' . hash('sha256', $concurrencyOriginal);
$concurrentEdit = json_encode([
    'jsonrpc' => '2.0',
    'id' => 2,
    'method' => 'oumv/applyEdit',
    'params' => [
        'path' => $concurrencyPath,
        'replacement' => "<?php\n\n\$value = 2;\n",
        'expectedVersion' => $concurrencyVersion,
    ],
], JSON_UNESCAPED_SLASHES) . "\n";
$openEditClient = static function () use ($phpBinary, $adapter, $root): array {
    $proc = proc_open([$phpBinary, $adapter, '--root', $root, '--stdio'], [
        0 => ['pipe', 'r'], 1 => ['pipe', 'w'], 2 => ['pipe', 'w'],
    ], $pipes);
    fwrite($pipes[0], json_encode([
        'jsonrpc' => '2.0', 'id' => 1, 'method' => 'oumv/handshake',
        'params' => ['protocolVersion' => '1.10.0'],
    ]) . "\n");
    fflush($pipes[0]);
    $handshakeRaw = fgets($pipes[1]);
    $handshakeReply = json_decode((string) $handshakeRaw, true);
    $sessionId = (string) ($handshakeReply['result']['sessionId'] ?? '');
    return [$proc, $pipes, $sessionId];
};
$first = $openEditClient();
$second = $openEditClient();
foreach ([$first, $second] as $client) {
    $payload = json_decode($concurrentEdit, true);
    $payload['params']['sessionId'] = $client[2];
    fwrite($client[1][0], json_encode($payload, JSON_UNESCAPED_SLASHES) . "\n");
    fflush($client[1][0]);
}
$firstResponse = json_decode((string) fgets($first[1][1]), true);
$secondResponse = json_decode((string) fgets($second[1][1]), true);
foreach ([$first, $second] as $client) {
    fclose($client[1][0]);
    fclose($client[1][1]);
    fclose($client[1][2]);
    proc_terminate($client[0]);
    proc_close($client[0]);
}
$concurrentCodes = [
    (int) ($firstResponse['error']['code'] ?? 0),
    (int) ($secondResponse['error']['code'] ?? 0),
];
sort($concurrentCodes);
check('concurrent OCC edits: one applies, one conflicts', $concurrentCodes === [-32001, 0], implode(',', $concurrentCodes));
check('concurrent OCC edits leave the winner bytes', str_contains((string) file_get_contents($root . '/' . $concurrencyPath), 'value = 2'));

// P0: mode defaulted to replace, so a symbol edit used to overwrite the file.
$symbolWithoutMode = rpc('oumv/applyEdit', [
    'path' => $probePath,
    'symbol' => 'value',
    'replacement' => "<?php\n\n\$value = 99;\n",
    'expectedVersion' => occ($probeOriginal),
]);
check('applyEdit symbol without mode is -32602', errorCode($symbolWithoutMode) === -32602, (string) errorCode($symbolWithoutMode));
check('applyEdit symbol without mode reason is mode_required_with_symbol', (errorData($symbolWithoutMode)['reason'] ?? '') === 'mode_required_with_symbol');
check('applyEdit symbol without mode wrote no bytes', readProbe($probePath) === $probeOriginal);
check('applyEdit symbol with mode=replace is -32602', errorCode(rpc('oumv/applyEdit', ['path' => $probePath, 'mode' => 'replace', 'symbol' => 'value', 'replacement' => "<?php\n", 'expectedVersion' => occ($probeOriginal)])) === -32602);
check('previewEdit symbol without mode is -32602', errorCode(rpc('oumv/previewEdit', ['path' => $probePath, 'symbol' => 'value', 'replacement' => "<?php\n", 'expectedVersion' => occ($probeOriginal)])) === -32602);

// --- applyEdit: patch ------------------------------------------------------

writeProbe('conformance/patch-unique.php', "<?php\n\n\$status = 'draft';\n");
$patchOriginal = readProbe('conformance/patch-unique.php');
$patched = result(rpc('oumv/applyEdit', [
    'path' => 'conformance/patch-unique.php',
    'mode' => 'patch',
    'expectedVersion' => occ($patchOriginal),
    'hunks' => [['target' => "'draft'", 'replacement' => "'published'"]],
]));
check('patch applies a unique hunk', ($patched['status'] ?? '') === 'APPLIED', json_encode($patched));
check('patch reports hunksApplied', ($patched['hunksApplied'] ?? 0) === 1);
$patchedBytes = readProbe('conformance/patch-unique.php');
check('patch wrote the spliced bytes', $patchedBytes === str_replace("'draft'", "'published'", $patchOriginal));
check('patch newVersion matches the bytes on disk', ($patched['newVersion'] ?? '') === occ($patchedBytes));
check('patch syntaxCheck passed', ($patched['syntaxCheck']['status'] ?? '') === 'passed');
check('patch keeps a backup outside the source directory', is_string($patched['backupPath'] ?? null) && str_contains((string) $patched['backupPath'], '/.tokensafe/backups/') && dirname((string) $patched['backupPath']) !== dirname($root . '/conformance/patch-unique.php'));
check('patch backup holds the previous bytes', (string) @file_get_contents((string) ($patched['backupPath'] ?? '')) === $patchOriginal);
check('patch leaves no temporary files', !glob($root . '/conformance/.patch-unique.php.oumv-*.tmp'));

writeProbe('conformance/patch-ambiguous.php', "<?php\n\n\$a = 'same';\n\$b = 'same';\n");
$ambiguousOriginal = readProbe('conformance/patch-ambiguous.php');
$ambiguous = rpc('oumv/applyEdit', [
    'path' => 'conformance/patch-ambiguous.php',
    'mode' => 'patch',
    'expectedVersion' => occ($ambiguousOriginal),
    'hunks' => [['target' => "'same'", 'replacement' => "'other'"]],
]);
check('patch ambiguous target is -32011', errorCode($ambiguous) === -32011, (string) errorCode($ambiguous));
check('patch ambiguous reason is target_not_unique', (errorData($ambiguous)['reason'] ?? '') === 'target_not_unique');
check('patch ambiguous reports the occurrence count', (errorData($ambiguous)['count'] ?? 0) === 2);
check('patch ambiguous reports the occurrence lines', (errorData($ambiguous)['lines'] ?? []) === [3, 4], json_encode(errorData($ambiguous)['lines'] ?? null));
check('patch ambiguous wrote no bytes', readProbe('conformance/patch-ambiguous.php') === $ambiguousOriginal);

$narrowedPatch = result(rpc('oumv/applyEdit', [
    'path' => 'conformance/patch-ambiguous.php',
    'mode' => 'patch',
    'expectedVersion' => occ($ambiguousOriginal),
    'hunks' => [['target' => "'same'", 'replacement' => "'other'", 'startLine' => 4, 'endLine' => 4]],
]));
check('patch startLine/endLine narrows the search', ($narrowedPatch['status'] ?? '') === 'APPLIED');
check('patch narrowed only the second occurrence', readProbe('conformance/patch-ambiguous.php') === str_replace("\$b = 'same';", "\$b = 'other';", $ambiguousOriginal));

writeProbe('conformance/patch-replace-all.php', "<?php\n\n\$a = 'x';\n\$b = 'x';\n");
$replaceAllOriginal = readProbe('conformance/patch-replace-all.php');
$replaceAll = result(rpc('oumv/applyEdit', [
    'path' => 'conformance/patch-replace-all.php',
    'mode' => 'patch',
    'expectedVersion' => occ($replaceAllOriginal),
    'hunks' => [['target' => "'x'", 'replacement' => "'y'", 'replaceAll' => true]],
]));
check('patch replaceAll rewrites every occurrence', ($replaceAll['status'] ?? '') === 'APPLIED' && substr_count(readProbe('conformance/patch-replace-all.php'), "'y'") === 2);

writeProbe('conformance/patch-atomic.php', "<?php\n\n\$value = 1;\n");
$atomicOriginal = readProbe('conformance/patch-atomic.php');
$atomic = rpc('oumv/applyEdit', [
    'path' => 'conformance/patch-atomic.php',
    'mode' => 'patch',
    'expectedVersion' => occ($atomicOriginal),
    'hunks' => [
        ['target' => '$value = 1;', 'replacement' => '$value = 2;'],
        ['target' => 'this-snippet-does-not-exist', 'replacement' => 'x'],
    ],
]);
check('patch fails atomically with -32009', errorCode($atomic) === -32009);
check('patch atomic failure wrote no bytes', readProbe('conformance/patch-atomic.php') === $atomicOriginal);

$stale = rpc('oumv/applyEdit', [
    'path' => 'conformance/patch-atomic.php',
    'mode' => 'patch',
    'expectedVersion' => 'sha256:' . str_repeat('0', 64),
    'hunks' => [['target' => '$value = 1;', 'replacement' => '$value = 2;']],
]);
check('patch rejects a stale version with -32001', errorCode($stale) === -32001);
check('patch without hunks is -32011', errorCode(rpc('oumv/applyEdit', ['path' => 'conformance/patch-atomic.php', 'mode' => 'patch', 'expectedVersion' => occ($atomicOriginal)])) === -32011);

// Wire 1.7.x: a hunk whose target is absent from the declared window but occurs
// EXACTLY ONCE in the file is applied at that occurrence and the move is
// reported in `relocated` instead of burning a -32009 round trip.
writeProbe('conformance/patch-window-miss.php', "<?php\n\n\$alpha = 1;\n\$beta = 2;\n");
$windowMissOriginal = readProbe('conformance/patch-window-miss.php');
$windowMiss = result(rpc('oumv/applyEdit', [
    'path' => 'conformance/patch-window-miss.php',
    'mode' => 'patch',
    'expectedVersion' => occ($windowMissOriginal),
    'hunks' => [['target' => '$beta = 2;', 'replacement' => '$beta = 3;', 'startLine' => 1, 'endLine' => 2]],
]));
check('patch window miss relocates a unique target', ($windowMiss['status'] ?? '') === 'APPLIED');
check('patch relocation reports the actual line', ($windowMiss['relocated'][0]['actualLine'] ?? 0) === 4, json_encode($windowMiss['relocated'] ?? null));
check('patch relocation reports the declared window', ($windowMiss['relocated'][0]['declaredStart'] ?? 0) === 1 && ($windowMiss['relocated'][0]['declaredEnd'] ?? 0) === 2, json_encode($windowMiss['relocated'] ?? null));
check('patch relocation applied the edit at the real occurrence', readProbe('conformance/patch-window-miss.php') === "<?php\n\n\$alpha = 1;\n\$beta = 3;\n");

// Multiple occurrences stay ambiguous: the -32009 still names where they are.
writeProbe('conformance/patch-window-ambiguous.php', "<?php\n\n\$beta = 2;\n\$beta = 2;\n");
$ambiguousOriginal = readProbe('conformance/patch-window-ambiguous.php');
$windowMiss = rpc('oumv/applyEdit', [
    'path' => 'conformance/patch-window-ambiguous.php',
    'mode' => 'patch',
    'expectedVersion' => occ($ambiguousOriginal),
    'hunks' => [['target' => '$beta = 2;', 'replacement' => '$beta = 3;', 'startLine' => 1, 'endLine' => 2]],
]);
$windowData = errorData($windowMiss);
check('patch ambiguous window miss is -32009', errorCode($windowMiss) === -32009);
check('patch window miss reports the target occurrences', ($windowData['occurrences'][0]['line'] ?? 0) === 3, json_encode($windowData['occurrences'] ?? null));
check('patch window miss suggests the window around the occurrence', ($windowData['suggestedWindow']['startLine'] ?? 0) === 1 && ($windowData['suggestedWindow']['endLine'] ?? 0) === 5, json_encode($windowData['suggestedWindow'] ?? null));
check('patch window miss wrote no bytes', readProbe('conformance/patch-window-ambiguous.php') === $ambiguousOriginal);

writeProbe('conformance/patch-nearest-miss.php', "<?php\n\nfunction alpha(): int\n{\n    return 41;\n}\n");
$nearestMiss = rpc('oumv/applyEdit', [
    'path' => 'conformance/patch-nearest-miss.php',
    'mode' => 'patch',
    'expectedVersion' => occ(readProbe('conformance/patch-nearest-miss.php')),
    'hunks' => [['target' => "function alpha(): int\n{\n    return 42;\n}", 'replacement' => 'function alpha(): int {}']],
]);
$nearestData = errorData($nearestMiss);
check('patch absent target is -32009', errorCode($nearestMiss) === -32009);
check('patch absent target names the nearest line', ($nearestData['nearest'][0]['line'] ?? 0) === 3, json_encode($nearestData['nearest'] ?? null));
check('patch absent target carries no occurrences', !array_key_exists('occurrences', $nearestData));
check('patch absent target suggests a window around the match', is_array($nearestData['suggestedWindow'] ?? null) && ($nearestData['suggestedWindow']['startLine'] ?? 0) <= 3 && ($nearestData['suggestedWindow']['endLine'] ?? 0) >= 3, json_encode($nearestData['suggestedWindow'] ?? null));

// --- applyEdit: replace / symbol / create / delete / rename ----------------

$replaceTarget = 'conformance/replace-target.php';
writeProbe($replaceTarget, "<?php\n\n\$value = 41;\n");
$replaceOriginal = readProbe($replaceTarget);
$replaced = result(rpc('oumv/applyEdit', ['path' => $replaceTarget, 'replacement' => "<?php\n\n\$value = 42;\n", 'expectedVersion' => occ($replaceOriginal)]));
check('replace applies with a matching version', ($replaced['status'] ?? '') === 'APPLIED');
check('replace returns newVersion for the written bytes', ($replaced['newVersion'] ?? '') === occ("<?php\n\n\$value = 42;\n"));
check('replace keeps a backup', is_string($replaced['backupPath'] ?? null) && is_file((string) $replaced['backupPath']));

$symbolTarget = 'conformance/symbol-probe.php';
writeProbe($symbolTarget, "<?php\n\nfunction value(): int\n{\n    return 41;\n}\n");
$symbolOriginal = readProbe($symbolTarget);
$symbolEdit = result(rpc('oumv/applyEdit', [
    'path' => $symbolTarget,
    'mode' => 'symbol',
    'symbol' => 'value',
    'replacement' => "function value(): int\n{\n    return 42;\n}",
    'expectedVersion' => occ($symbolOriginal),
]));
check('symbol edit replaces only the symbol', readProbe($symbolTarget) === "<?php\n\nfunction value(): int\n{\n    return 42;\n}\n");
check('symbol edit keeps the file prefix and suffix', str_starts_with(readProbe($symbolTarget), '<?php'));
check('symbol edit returns the new version', ($symbolEdit['newVersion'] ?? '') === occ(readProbe($symbolTarget)));
check('symbol edit without symbol is -32011', errorCode(rpc('oumv/applyEdit', ['path' => $symbolTarget, 'mode' => 'symbol', 'replacement' => 'x', 'expectedVersion' => occ(readProbe($symbolTarget))])) === -32011);
check('symbol edit unknown symbol is -32009', errorCode(rpc('oumv/applyEdit', ['path' => $symbolTarget, 'mode' => 'symbol', 'symbol' => 'nope', 'replacement' => 'x', 'expectedVersion' => occ(readProbe($symbolTarget))])) === -32009);

$created = result(rpc('oumv/applyEdit', ['path' => 'conformance/created.php', 'mode' => 'create', 'replacement' => "<?php\n\n\$new = true;\n"]));
check('create writes a new file', ($created['created'] ?? false) === true && is_file($root . '/conformance/created.php'));
check('create returns the content version', ($created['newVersion'] ?? '') === occ("<?php\n\n\$new = true;\n"));
check('create refuses an existing file with -32001', errorCode(rpc('oumv/applyEdit', ['path' => 'conformance/created.php', 'mode' => 'create', 'replacement' => "<?php\n"])) === -32001);
check('create forbids expectedVersion with -32011', errorCode(rpc('oumv/applyEdit', ['path' => 'conformance/created2.php', 'mode' => 'create', 'replacement' => "<?php\n", 'expectedVersion' => occ('x')])) === -32011);

writeProbe('conformance/delete-probe.php', "<?php\n\n\$gone = true;\n");
$deleteVersion = occ(readProbe('conformance/delete-probe.php'));
check('delete forbids replacement with -32011', errorCode(rpc('oumv/applyEdit', ['path' => 'conformance/delete-probe.php', 'mode' => 'delete', 'replacement' => 'x', 'expectedVersion' => $deleteVersion])) === -32011);
$deleted = result(rpc('oumv/applyEdit', ['path' => 'conformance/delete-probe.php', 'mode' => 'delete', 'expectedVersion' => $deleteVersion]));
check('delete removes the file', ($deleted['deleted'] ?? false) === true && !is_file($root . '/conformance/delete-probe.php'));
check('delete reports a skipped syntax check', ($deleted['syntaxCheck']['status'] ?? '') === 'skipped');

writeProbe('conformance/rename-probe.php', "<?php\n\n\$moved = true;\n");
$renameVersion = occ(readProbe('conformance/rename-probe.php'));
$renamed = result(rpc('oumv/applyEdit', ['path' => 'conformance/rename-probe.php', 'mode' => 'rename', 'renameTo' => 'conformance/renamed-probe.php', 'expectedVersion' => $renameVersion]));
check('rename moves the file', ($renamed['newPath'] ?? '') === 'conformance/renamed-probe.php' && is_file($root . '/conformance/renamed-probe.php'));
check('rename without renameTo is -32011', errorCode(rpc('oumv/applyEdit', ['path' => 'conformance/renamed-probe.php', 'mode' => 'rename', 'expectedVersion' => occ(readProbe('conformance/renamed-probe.php'))])) === -32011);
check('rename onto an existing file is -32001', errorCode(rpc('oumv/applyEdit', ['path' => 'conformance/renamed-probe.php', 'mode' => 'rename', 'renameTo' => 'conformance/created.php', 'expectedVersion' => occ(readProbe('conformance/renamed-probe.php'))])) === -32001);
check('rename to a traversal path is -32003', errorCode(rpc('oumv/applyEdit', ['path' => 'conformance/renamed-probe.php', 'mode' => 'rename', 'renameTo' => '../escape.php', 'expectedVersion' => occ(readProbe('conformance/renamed-probe.php'))])) === -32003);

// --- route catalog: array-form groups, resource filters, invalidation ------

$extraRoutes = <<<'PHP'
<?php

use App\Http\Controllers\UserController;
use Illuminate\Support\Facades\Route;

Route::group(['prefix' => 'v2'], function () {
    Route::get('/users', [UserController::class, 'index']);
});

Route::resource('widgets', UserController::class)->only(['index', 'show']);
PHP;

$createdRoutes = result(rpc('oumv/applyEdit', ['path' => 'routes/extra.php', 'mode' => 'create', 'replacement' => $extraRoutes]));
check('create accepts a new route file', ($createdRoutes['created'] ?? false) === true, json_encode($createdRoutes));
$l1After = result(rpc('oumv/observe', ['level' => 'L1']));
$after = [];
foreach (($l1After['data']['routes'] ?? []) as $route) {
    $after[$route['method'] . ' ' . $route['path']] = $route['handlerName'];
}
check('array-form group prefix is applied', ($after['GET /v2/users'] ?? '') === 'UserController#index', json_encode(array_keys($after)));
check('resource only() filters the actions', isset($after['GET /widgets'], $after['GET /widgets/{widget}']) && !isset($after['GET /widgets/create']) && !isset($after['DELETE /widgets/{widget}']));
// 27 baseline + 3 routes from the created route file.
check('catalog invalidates after a mutation', ($l1After['data']['total'] ?? 0) === 30, (string) ($l1After['data']['total'] ?? 0));

// --- verify ---------------------------------------------------------------

$verify = result(rpc('oumv/verify', ['target' => 'GET /health', 'action' => 'conformance-probe']));
check('verify returns a status', in_array($verify['status'] ?? '', ['passed', 'failed'], true));
check('verify reports real timings', is_numeric($verify['timings']['t_total_ms'] ?? null) && ($verify['timings']['t_total_ms'] ?? -1) >= 0);
check('verify states what it checked', is_array($verify['scope']['checked'] ?? null) && ($verify['scope']['checked'] ?? []) !== []);
check('verify states what it did not execute', in_array('runtime dispatch of the request (no --app-url configured)', $verify['scope']['notExecuted'] ?? [], true));
check('verify resolves a route target to its handler file', ($verify['diff']['checkedFile'] ?? '') === 'app/Http/Controllers/HealthController.php', json_encode($verify['diff'] ?? []));
check('verify passes on a valid handler', ($verify['status'] ?? '') === 'passed', json_encode($verify['diff'] ?? []));

$sandboxVerify = result(rpc('oumv/verify', ['target' => 'GET /health', 'sandbox' => ['mode' => 'rollback']]));
// Without the Laravel middleware installed the header is absent: the honest answer
// is "unverified", never an invented rollback.
check('a sandbox verify without the middleware reports unverified', ($sandboxVerify['rollbackStatus'] ?? '') === 'unverified', json_encode($sandboxVerify['rollbackStatus'] ?? null));
check('no observed rollback means rolledBack=false', ($sandboxVerify['rolledBack'] ?? true) === false);
check('the sandbox verdict names its driver', ($sandboxVerify['dbDiff']['driver'] ?? '') === 'app-middleware');

$verifyFile = result(rpc('oumv/verify', ['target' => 'app/Http/Controllers/UserController.php']));
check('verify accepts a plain workspace file', ($verifyFile['status'] ?? '') === 'passed' && ($verifyFile['diff']['checkedFile'] ?? '') === 'app/Http/Controllers/UserController.php');

$multi = result(rpc('oumv/verify', ['target' => 'GET /health', 'steps' => [
    ['target' => 'GET /health'],
    ['target' => 'GET /users'],
]]));
check('verify multi-step returns one entry per step', count($multi['steps'] ?? []) === 2);
check('verify multi-step reports a status', in_array($multi['status'] ?? '', ['passed', 'failed'], true));

$verifyMissing = result(rpc('oumv/verify', ['target' => 'GET /no-such-route']));
check('verify of an unknown target fails instead of pretending', ($verifyMissing['status'] ?? '') === 'failed' && str_contains((string) ($verifyMissing['diff']['error'] ?? ''), 'matches no route'), json_encode($verifyMissing));

// --- verify: expect against a dispatched response --------------------------

$appPort = 18900 + random_int(0, 400);
$appRouter = sys_get_temp_dir() . '/oumv-selftest-app-' . getmypid() . '.php';
$appLog = $appRouter . '.log';
$appBatch = $appRouter . '.batch';
file_put_contents($appRouter, "<?php header('Content-Type: application/json');"
    . " file_put_contents('{$appLog}', \$_SERVER['REQUEST_METHOD'] . ' ' . \$_SERVER['REQUEST_URI'] . PHP_EOL, FILE_APPEND);"
    . " if (\$_SERVER['REQUEST_URI'] === '/__oumv/sandbox-batch') {"
    . " if (!is_file('{$appBatch}')) { http_response_code(404); echo '{}'; return; }"
    . " \$in = json_decode(file_get_contents('php://input'), true);"
    . " header('X-TokenSafe-Rollback: ' . (isset(\$_SERVER['HTTP_X_TOKENSAFE_DRY_RUN']) ? 'verified' : 'unverified'));"
    . " echo json_encode(['singleTransaction' => true, 'steps' => array_map(fn (\$s) => ['target' => \$s['target'], 'statusCode' => \$s['target'] === 'GET /gone' ? 404 : 200, 'responseBody' => '{\"total\":1}'], \$in['steps'])]); return; }"
    . " echo json_encode(['total' => 1, 'items' => [['id' => 7]], 'pad' => str_repeat('x', 5000)]);");
$appServer = proc_open([$phpBinary, '-S', "127.0.0.1:{$appPort}", $appRouter], $descriptors, $appPipes);
for ($attempt = 0; $attempt < 50 && @file_get_contents("http://127.0.0.1:{$appPort}/") === false; $attempt++) {
    usleep(100000);
}
$appProc = proc_open([$phpBinary, $adapter, '--root', $root, '--stdio', '--app-url', "http://127.0.0.1:{$appPort}"], $descriptors, $appClient);
$appSession = '';
$appVerify = static function (string $method, array $params) use ($appClient, &$appSession): array {
    fwrite($appClient[0], json_encode(['jsonrpc' => '2.0', 'id' => 1, 'method' => $method, 'params' => $params + ['sessionId' => $appSession]], JSON_UNESCAPED_SLASHES) . "\n");
    fflush($appClient[0]);
    return result((array) json_decode((string) fgets($appClient[1]), true));
};
$appSession = (string) ($appVerify('oumv/handshake', [])['sessionId'] ?? '');
$wrong = ['fields' => ['total' => 2]];
$right = ['statusCode' => [200, 201], 'fields' => ['total' => 1, 'items[0].id' => 7], 'predicates' => [['path' => 'total', 'op' => 'gte', 'value' => 1]]];
$unmet = $appVerify('oumv/verify', ['target' => 'GET /a', 'expect' => $wrong]);
check('an unmet expect fails the verdict', [$unmet['status'] ?? '', $unmet['transportStatus'] ?? '', $unmet['assertionStatus'] ?? ''] === ['failed', 'passed', 'failed'], json_encode($unmet));
check('an unmet expect lists its mismatch', count($unmet['assertionMismatches'] ?? []) === 1);
$met = $appVerify('oumv/verify', ['target' => 'GET /a', 'expect' => $right]);
check('a met expect passes on a body longer than the excerpt', [$met['status'] ?? '', $met['assertionStatus'] ?? ''] === ['passed', 'passed'], json_encode($met['assertionMismatches'] ?? null));
$unrun = $appVerify('oumv/verify', ['target' => 'GET /a', 'expect' => ['statusCode' => 200, 'sqlInvariants' => [['query' => 'SELECT 1']]]]);
check('sqlInvariants nobody ran are not a pass', ($unrun['assertionStatus'] ?? '') === 'not_checked');
$scenario = $appVerify('oumv/verify', ['target' => 'GET /a', 'steps' => [['target' => 'GET /a', 'expect' => $wrong], ['target' => 'GET /b']]]);
check('an unmet step expect fails the scenario', [$scenario['status'] ?? '', $scenario['assertionStatus'] ?? '', $scenario['steps'][0]['assertionStatus'] ?? ''] === ['failed', 'failed', 'failed'], json_encode($scenario['status'] ?? null));

// A multi-step rollback scenario is never dispatched live.
$sandboxed = ['target' => 'POST /orders', 'sandbox' => ['mode' => 'rollback'], 'steps' => [['target' => 'POST /orders'], ['target' => 'GET /orders', 'expect' => ['fields' => ['total' => 1]]]]];
@unlink($appLog);
fwrite($appClient[0], json_encode(['jsonrpc' => '2.0', 'id' => 1, 'method' => 'oumv/verify', 'params' => $sandboxed + ['sessionId' => $appSession]], JSON_UNESCAPED_SLASHES) . "\n");
fflush($appClient[0]);
$refused = (array) json_decode((string) fgets($appClient[1]), true);
check('a rollback scenario without the batch endpoint is -32006', errorCode($refused) === -32006 && (errorData($refused)['reason'] ?? '') === 'multi_step_sandbox_unsupported', json_encode($refused));
check('the refused scenario dispatched no step', trim((string) @file_get_contents($appLog)) === 'POST /__oumv/sandbox-batch', (string) @file_get_contents($appLog));
touch($appBatch);
@unlink($appLog);
$rolled = $appVerify('oumv/verify', $sandboxed);
check('a rollback scenario goes out as one batch', trim((string) @file_get_contents($appLog)) === 'POST /__oumv/sandbox-batch', (string) @file_get_contents($appLog));
check('a rollback scenario reports the rollback', [$rolled['status'] ?? '', $rolled['rolledBack'] ?? null, $rolled['rollbackStatus'] ?? ''] === ['passed', true, 'verified'], json_encode($rolled));
check('a batched step is checked against its expect', ($rolled['steps'][1]['assertionStatus'] ?? '') === 'passed', json_encode($rolled['steps'] ?? null));
$sandboxed['steps'][] = ['target' => 'GET /gone'];
check('a failed batched step fails the scenario', ($appVerify('oumv/verify', $sandboxed)['status'] ?? '') === 'failed');
$static = result(rpc('oumv/verify', ['target' => 'GET /health', 'expect' => $right]));
check('expect without a dispatched response is not_checked', ($static['assertionStatus'] ?? '') === 'not_checked');
foreach ([...$appClient, ...$appPipes] as $pipe) {
    fclose($pipe);
}
foreach ([$appProc, $appServer] as $child) {
    proc_terminate($child);
    proc_close($child);
}
foreach ([$appRouter, $appLog, $appBatch] as $file) {
    @unlink($file);
}

// --- idempotency: a preview never answers for its apply --------------------

$keyedPath = 'conformance/keyed.php';
writeProbe($keyedPath, "<?php\n\n\$value = 1;\n");
$keyedOriginal = readProbe($keyedPath);
$keyed = ['path' => $keyedPath, 'replacement' => "<?php\n\n\$value = 2;\n", 'expectedVersion' => occ($keyedOriginal), 'idempotencyKey' => 'preview-then-apply'];
check('keyed preview answers', (result(rpc('oumv/previewEdit', $keyed))['status'] ?? '') === 'PREVIEW');
$keyedApply = rpc('oumv/applyEdit', $keyed);
check('an apply reusing its preview key is -32001', errorCode($keyedApply) === -32001 && (errorData($keyedApply)['reason'] ?? '') === 'idempotency_key_reused', json_encode($keyedApply));
check('the refused apply wrote nothing', readProbe($keyedPath) === $keyedOriginal);

// --- applyEdit: inline verify (wire 1.7.0) --------------------------------

$inlineTarget = 'conformance/inline-verify.php';
writeProbe($inlineTarget, "<?php\n\n\$value = 1;\n");
$inlineOriginal = readProbe($inlineTarget);
$inline = result(rpc('oumv/applyEdit', [
    'path' => $inlineTarget,
    'mode' => 'patch',
    'expectedVersion' => occ($inlineOriginal),
    'hunks' => [['target' => '$value = 1;', 'replacement' => '$value = 2;']],
    'verify' => ['target' => 'GET /health'],
]));
check('inline verify applies the edit', ($inline['status'] ?? '') === 'APPLIED' && readProbe($inlineTarget) === "<?php\n\n\$value = 2;\n");
check('inline verify returns the verify result', ($inline['verify']['status'] ?? '') === 'passed', json_encode($inline['verify'] ?? null));
check('inline verify never sets verifyError on success', !array_key_exists('verifyError', $inline));
check('inline verify resolves the endpoint handler', ($inline['verify']['diff']['checkedFile'] ?? '') === 'app/Http/Controllers/HealthController.php');

$inlineErrored = result(rpc('oumv/applyEdit', [
    'path' => $inlineTarget,
    'replacement' => "<?php\n\n\$value = 3;\n",
    'expectedVersion' => occ(readProbe($inlineTarget)),
    'verify' => [],
]));
check('inline verify keeps the edit when the probe errors', ($inlineErrored['status'] ?? '') === 'APPLIED' && readProbe($inlineTarget) === "<?php\n\n\$value = 3;\n");
check('inline verify reports verifyError instead of verify', ($inlineErrored['verifyError']['code'] ?? 0) === -32602 && !array_key_exists('verify', $inlineErrored), json_encode($inlineErrored['verifyError'] ?? null));

$inlineBatchOriginal = readProbe($inlineTarget);
$inlineBatch = rpc('oumv/applyEdit', [
    'edits' => [
        ['path' => 'conformance/inline-batch.php', 'mode' => 'create', 'replacement' => "<?php\n\n\$batch = true;\n"],
        ['path' => $inlineTarget, 'mode' => 'replace', 'expectedVersion' => occ($inlineBatchOriginal), 'replacement' => "<?php\n\n\$value = 4;\n"],
    ],
    'verify' => ['target' => 'GET /health'],
]);
check('batch with verify is -32011', errorCode($inlineBatch) === -32011, (string) errorCode($inlineBatch));
check('batch with verify reason is verify_not_batchable', (errorData($inlineBatch)['reason'] ?? '') === 'verify_not_batchable');
check('batch with verify wrote nothing', readProbe($inlineTarget) === $inlineBatchOriginal && !is_file($root . '/conformance/inline-batch.php'));

$batchNoVerify = result(rpc('oumv/applyEdit', [
    'edits' => [
        ['path' => 'conformance/inline-batch.php', 'mode' => 'create', 'replacement' => "<?php\n\n\$batch = true;\n"],
    ],
]));
check('a batch without verify still applies', ($batchNoVerify['status'] ?? '') === 'APPLIED' && is_file($root . '/conformance/inline-batch.php'));

// --- understand / L4 ------------------------------------------------------

$impact = result(rpc('oumv/understand', ['query' => 'impact', 'target' => 'GET /users']));
check('impact echoes the target', ($impact['impact']['target'] ?? '') === 'GET /users');
check('impact lists the affected handler', in_array('UserController#index', $impact['impact']['affectedSymbols'] ?? [], true));
check('impact is honest about evidence', in_array($impact['impact']['evidence']['provenance'] ?? '', ['static', 'runtime', 'contract', 'inferred', 'external'], true));

$causality = result(rpc('oumv/understand', ['query' => 'causality', 'target' => 'GET /health']));
check('causality is not observed without traces', ($causality['causality']['observed'] ?? true) === false);
check('causality explains the missing evidence', strlen((string) ($causality['causality']['note'] ?? '')) > 20);
check('causality never fabricates a root cause', ($causality['causality']['rootCause'] ?? '') === 'unknown');

$l4 = rpc('oumv/observe', ['level' => 'L4']);
check('L4 without --app-url is an honest -32006', ($l4['error']['code'] ?? 0) === -32006);
check('L4 explains that a trace is never fabricated', str_contains((string) ($l4['error']['message'] ?? ''), 'No trace is ever fabricated'));

// --- descriptor / notifications ------------------------------------------

$descriptor = result(rpc('oumv/descriptor'));
check('descriptor is a backend discovery record', ($descriptor['type'] ?? '') === 'backend' && ($descriptor['capabilities']['transports'] ?? []) === ['stdio']);
check('descriptor never carries a session token', !array_key_exists('sessionToken', $descriptor));

$before = $checks;
fwrite($pipes[0], '{"jsonrpc":"2.0","method":"oumv/observe","params":{"level":"L0"}}' . "\n");
fflush($pipes[0]);
$read = [$pipes[1]];
$write = null;
$except = null;
$ready = @stream_select($read, $write, $except, 1);
check('a notification gets no response line', $ready === 0);

fwrite($pipes[0], "{not json\n");
fflush($pipes[0]);
$read = [$pipes[1]];
$ready = @stream_select($read, $write, $except, 5);
$parseLine = $ready === 1 ? json_decode(trim((string) fgets($pipes[1])), true) : null;
check('malformed JSON is -32700', (int) ($parseLine['error']['code'] ?? 0) === -32700);

// --- read-only profile through the environment (stdio) ----------------------
//
// The engine's spawn_env() exports OUMV_READ_ONLY=1 for every transport, so a
// `--stdio` child must honour it too. It used to be applied only in the
// cli-server SAPI, which silently kept the write methods registered.

$readOnlyEnv = getenv();
$readOnlyEnv['OUMV_READ_ONLY'] = '1';
$roProcess = proc_open([$phpBinary, $adapter, '--root', $root, '--stdio'], $descriptors, $roPipes, null, $readOnlyEnv);
check('read-only child starts', is_resource($roProcess));

if (is_resource($roProcess)) {
    $roRpc = static function (int $id, string $method, array $params) use ($roPipes): array {
        fwrite($roPipes[0], json_encode(['jsonrpc' => '2.0', 'id' => $id, 'method' => $method, 'params' => $params], JSON_UNESCAPED_SLASHES) . "\n");
        fflush($roPipes[0]);
        $read = [$roPipes[1]];
        $write = null;
        $except = null;
        if (@stream_select($read, $write, $except, 20) !== 1) {
            return [];
        }
        $decoded = json_decode(trim((string) fgets($roPipes[1])), true);
        return is_array($decoded) ? $decoded : [];
    };

    $roHandshake = $roRpc(1, 'oumv/handshake', ['protocolVersion' => '1.0.0']);
    $roCaps = $roHandshake['result']['capabilities'] ?? [];
    check('read-only handshake (stdio env) advertises readOnly', ($roCaps['readOnly'] ?? false) === true);
    check('read-only handshake omits mutate', !array_key_exists('mutate', $roCaps));
    check('read-only handshake omits verify', !array_key_exists('verify', $roCaps));

    $roEdit = $roRpc(2, 'oumv/applyEdit', ['path' => 'routes/web.php', 'replacement' => 'x', 'expectedVersion' => 'deadbeef']);
    check('read-only applyEdit under stdio is -32601', errorCode($roEdit) === -32601, (string) errorCode($roEdit));
    $roObserve = $roRpc(3, 'oumv/observe', ['level' => 'L0', 'sessionId' => (string) ($roHandshake['result']['sessionId'] ?? '')]);
    check('read-only observe still answers under stdio', isset($roObserve['result']));

    fclose($roPipes[0]);
    fclose($roPipes[1]);
    fclose($roPipes[2]);
    proc_close($roProcess);
}

// --- shutdown -------------------------------------------------------------

finish();

package dev.tokensafe.oumv;

import java.io.BufferedReader;
import java.io.BufferedWriter;
import java.io.Closeable;
import java.io.IOException;
import java.io.InputStreamReader;
import java.io.OutputStreamWriter;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.security.MessageDigest;
import java.util.List;
import java.util.Map;

/**
 * JDK-only self-test for the OumvSpring adapter. It spawns the adapter exactly
 * as shipped (single-file source launcher, stdio transport) and asserts the
 * wire behaviour the TypeScript conformance suite covers, without requiring
 * Node or the OUMV packages:
 * handshake, L0-L3 observe, getSource, applyEdit patch/OCC/guards, verify,
 * understand and session lifecycle.
 *
 * Usage (normally through selftest.sh):
 *   java -cp <classes> dev.tokensafe.oumv.Selftest <fixtureRoot> <verifyFile> <OumvSpring.java>
 */
public final class Selftest {

    static int checks;
    static int failures;

    /** Creates the §14.2 fixture table the sidecar is allowed to read. */
    static void prepareQueryFixture(Path db) throws Exception {
        try (java.sql.Connection connection = java.sql.DriverManager.getConnection("jdbc:sqlite:" + db);
             java.sql.Statement statement = connection.createStatement()) {
            statement.execute("DROP TABLE IF EXISTS oumv_selftest");
            statement.execute("CREATE TABLE oumv_selftest (id INTEGER PRIMARY KEY, name TEXT NOT NULL)");
            statement.execute("INSERT INTO oumv_selftest (id, name) VALUES (1, 'probe')");
        }
    }

    static void runQuery(Client client) throws Exception {
        System.out.println();
        System.out.println("---- §14.2 read-only query (--db)");
        Map<String, Object> handshake = result(client.call("oumv/handshake",
                OumvSpring.map("protocolVersion", "1.10.0")), "handshake");
        checkEquals(deep(handshake, "capabilities", "observeQuery", "readOnly"), Boolean.TRUE,
                "with --db the handshake advertises observeQuery.readOnly");

        Map<String, Object> rows = result(client.call("oumv/query",
                OumvSpring.map("sql", "SELECT id, name FROM oumv_selftest ORDER BY id")), "query select");
        checkEquals(rows.get("columns"), List.of("id", "name"), "query answers the column labels");
        check(((Number) rows.get("rowCount")).intValue() == 1, "query answers one row");
        Object firstRow = ((List<?>) rows.get("rows")).get(0);
        checkEquals(firstRow, List.of(1L, "probe"), "query answers the row values");
        checkEquals(rows.get("truncated"), Boolean.FALSE, "query reports untruncated");

        Map<String, Object> star = result(client.call("oumv/query", OumvSpring.map("sql", "SELECT 1")), "query select 1");
        check(((Number) star.get("rowCount")).intValue() == 1, "SELECT 1 answers one row");

        expectError(client.call("oumv/query", OumvSpring.map("sql", "INSERT INTO oumv_selftest (name) VALUES ('x')")),
                -32003, "a write statement is -32003");
        expectError(client.call("oumv/query", OumvSpring.map("sql", "DELETE FROM oumv_selftest")),
                -32003, "a delete statement is -32003");
        expectError(client.call("oumv/query", OumvSpring.map("sql", "SELECT 1; DROP TABLE oumv_selftest")),
                -32003, "a stacked statement is -32003");
        expectError(client.call("oumv/query", OumvSpring.map("sql",
                        "WITH d AS (DELETE FROM oumv_selftest RETURNING id) SELECT * FROM d")),
                -32003, "a data-modifying CTE is -32003");
        expectError(client.call("oumv/query", OumvSpring.map("sql", "PRAGMA writable_schema = 1")),
                -32003, "a mutating PRAGMA is -32003");
        expectError(client.call("oumv/query", OumvSpring.map("sql", "PRAGMA query_only(0)")),
                -32003, "functional PRAGMA query_only(0) is -32003");
        expectError(client.call("oumv/query", OumvSpring.map("sql", "PRAGMA journal_mode(WAL)")),
                -32003, "functional PRAGMA journal_mode(WAL) is -32003");
        expectError(client.call("oumv/query", OumvSpring.map("sql", "PRAGMA cache_size = 10")),
                -32003, "PRAGMA cache_size assignment is -32003");
        expectError(client.call("oumv/query", OumvSpring.map("sql", "SELECT '\\'; DROP TABLE oumv_selftest; --'")),
                -32003, "backslash-quote escape in single-quoted string is -32003");
        expectError(client.call("oumv/query", OumvSpring.map("sql", "SELECT 1 /* unclosed")),
                -32003, "unclosed block comment is -32003");
        expectError(client.call("oumv/query", OumvSpring.map("sql", "SELECT 'unclosed")),
                -32003, "unclosed single-quoted literal is -32003");
        expectError(client.call("oumv/query", OumvSpring.map("sql", "BEGIN")),
                -32003, "BEGIN is -32003");
        expectError(client.call("oumv/query", OumvSpring.map("sql", "COMMIT")),
                -32003, "COMMIT is -32003");
        expectError(client.call("oumv/query", OumvSpring.map("sql", "ROLLBACK")),
                -32003, "ROLLBACK is -32003");
        expectError(client.call("oumv/query", OumvSpring.map("sql", "SAVEPOINT s1")),
                -32003, "SAVEPOINT is -32003");
        expectError(client.call("oumv/query", OumvSpring.map("sql", "RELEASE s1")),
                -32003, "RELEASE is -32003");
        for (String badSql : List.of(
                "SELECT 1 /*!50000 INTO OUTFILE '/tmp/x' */",
                "SELECT /* /* */ ' */ ; DROP TABLE oumv_selftest; -- '",
                "WITH a AS (SELECT $$'$$), b AS (DELETE FROM oumv_selftest RETURNING *) SELECT * FROM b",
                "SELECT $tag$hello$tag$",
                "SELECT 1 # ' \n DROP TABLE oumv_selftest -- '",
                "SELECT 'x\\' ' DROP TABLE oumv_selftest -- '",
                "SET search_path TO public",
                "SELECT LOAD_FILE('/etc/passwd')",
                "SELECT LO_EXPORT(1, '/tmp/x')",
                "SELECT pg_read_file('/etc/passwd')",
                "SELECT dblink('host=evil', 'SELECT 1')",
                "SELECT set_config('search_path', 'public', false)")) {
            expectError(client.call("oumv/query", OumvSpring.map("sql", badSql)),
                    -32003, "adversarial SQL rejected: " + badSql);
        }
        Map<String, Object> second = result(client.call("oumv/query",
                OumvSpring.map("sql", "SELECT COUNT(*) FROM oumv_selftest")), "query reuse cached connection");
        checkEquals(((List<?>) second.get("rows")).get(0), List.of(1L),
                "reused read-only DB connection still returns exact row count");
    }

    /** The stripper decides for an unknown engine, so dialect-dependent text is refused. */
    static void runSqlValidator() {
        System.out.println();
        System.out.println("---- read-only SQL validator across dialects");
        for (String sql : List.of(
                "SELECT 1; DROP TABLE t",
                "SELECT 1--1; DROP TABLE t",                    // MySQL: `--` without a space is arithmetic
                "SELECT \"a\\\"\" ; DROP TABLE t -- \"",        // MySQL: backslash escapes in double quotes
                "SELECT 1 -- x\r; DROP TABLE t",                // PostgreSQL: CR ends a line comment
                "SELECT 1 AS [']; DROP TABLE t; --']",          // SQLite / SQL Server bracket identifiers
                "SELECT 1 AS [a]]']; DROP TABLE t; --'",        // SQL Server: ]] is an escaped bracket
                "SELECT 1 AS [-- ]; DROP TABLE t",              // comment marker inside a bracket identifier
                "SELECT $\u00e9$'$\u00e9$; DROP TABLE t --'",   // PostgreSQL: non-ASCII dollar-quote tag
                "SELECT 1 /*M!50000 ; DROP TABLE t */",         // MariaDB executable comment
                "SELECT \"pg_read_file\"('/etc/passwd')",       // quoted name hides the function
                "SELECT \"set_config\" /* x */ ('a','b',true)")) {
            check(OumvSpring.Engine.validateReadOnlySql(sql) != null, "refused: " + sql.replace("\r", "\\r"));
        }
        for (String sql : List.of(
                "SELECT 1;",
                "SELECT ';' AS x",
                "SELECT 'it''s; fine'",
                "SELECT \"a;b\" FROM t WHERE \"b\" IN (1)",
                "SELECT 1 -- it's a note; really\n",
                "SELECT 1 -- windows\r\n FROM t",
                "SELECT 1; -- done",
                "/* a; b */ SELECT 1",
                "SELECT 1 --\n",
                "SELECT ARRAY['a','b'][1]",
                "SELECT 'C:\\dir' AS p",
                "SELECT * FROM t WHERE id = $1",
                "WITH x AS (SELECT 1) SELECT * FROM x")) {
            checkEquals(OumvSpring.Engine.validateReadOnlySql(sql), null,
                    "accepted: " + sql.replace("\r", "\\r").replace("\n", "\\n"));
        }
    }

    /** `expect`, and keyed edits whose inline verify is still waiting for the application. */
    static void runDispatched(Path adapter, Path root) throws Exception {
        System.out.println();
        System.out.println("---- verify expect and idempotency against a live application (--app-url)");
        String body = "{\"total\":1,\"items\":[{\"id\":7}],\"pad\":\"" + "x".repeat(5000) + "\"}";
        java.util.concurrent.atomic.AtomicInteger slowCalls = new java.util.concurrent.atomic.AtomicInteger();
        com.sun.net.httpserver.HttpServer app = com.sun.net.httpserver.HttpServer.create(
                new java.net.InetSocketAddress("127.0.0.1", 0), 0);
        app.createContext("/", exchange -> {
            if (exchange.getRequestURI().getPath().equals("/slow")) {
                slowCalls.incrementAndGet();
                try {
                    Thread.sleep(400);
                } catch (InterruptedException err) {
                    Thread.currentThread().interrupt();
                }
            }
            byte[] bytes = body.getBytes(StandardCharsets.UTF_8);
            exchange.sendResponseHeaders(200, bytes.length);
            exchange.getResponseBody().write(bytes);
            exchange.close();
        });
        app.start();
        try (Client client = new Client("java", adapter.toString(), "--root", root.toString(), "--stdio",
                "--app-url", "http://127.0.0.1:" + app.getAddress().getPort())) {
            Map<String, Object> wrong = OumvSpring.map("fields", OumvSpring.map("total", 2));
            Map<String, Object> right = OumvSpring.map(
                    "statusCode", List.of(200, 201),
                    "fields", OumvSpring.map("total", 1, "items[0].id", 7),
                    "predicates", List.of(OumvSpring.map("path", "total", "op", "gte", "value", 1)));

            Map<String, Object> failed = result(client.call("oumv/verify",
                    OumvSpring.map("target", "GET /a", "expect", wrong)), "verify unmet expect");
            checkEquals(failed.get("status"), "failed", "an unmet expect fails the verdict");
            checkEquals(failed.get("transportStatus"), "passed", "the transport verdict stays separate");
            checkEquals(failed.get("assertionStatus"), "failed", "an unmet expect is assertionStatus=failed");
            check(failed.get("assertionMismatches") instanceof List<?> list && list.size() == 1,
                    "the mismatch is reported");

            Map<String, Object> passed = result(client.call("oumv/verify",
                    OumvSpring.map("target", "GET /a", "expect", right)), "verify met expect");
            checkEquals(passed.get("assertionStatus"), "passed", "a met expect passes on a body longer than the excerpt");

            Map<String, Object> unchecked = result(client.call("oumv/verify", OumvSpring.map("target", "GET /a",
                    "expect", OumvSpring.map("statusCode", 200, "sqlInvariants",
                            List.of(OumvSpring.map("query", "SELECT 1"))))), "verify sqlInvariants");
            checkEquals(unchecked.get("assertionStatus"), "not_checked", "sqlInvariants nobody ran are not a pass");

            Map<String, Object> steps = result(client.call("oumv/verify", OumvSpring.map("target", "GET /a",
                    "steps", List.of(OumvSpring.map("target", "GET /a", "expect", wrong),
                            OumvSpring.map("target", "GET /b")))), "verify step expect");
            checkEquals(steps.get("status"), "failed", "an unmet step expect fails the scenario");
            checkEquals(steps.get("assertionStatus"), "failed", "the scenario reports the step assertion");
            check(steps.get("statusCode") instanceof Number code && code.intValue() == 200,
                    "a dispatched scenario reports its last status code");

            String rel = "sandbox/Keyed.java";
            String source = "class Keyed {\n    int value() {\n        return 1;\n    }\n}\n";
            Files.writeString(root.resolve(rel), source);
            Map<String, Object> edit = OumvSpring.map("path", rel, "mode", "symbol", "symbol", "value",
                    "replacement", "int value() {\n        return 2;\n    }", "expectedVersion", occ(source),
                    "sessionId", client.ensureSession());

            Map<String, Object> previewParams = new java.util.LinkedHashMap<>(edit);
            previewParams.put("idempotencyKey", "preview-key");
            Map<String, Object> preview = result(client.call("oumv/previewEdit", previewParams), "preview symbol");
            Object previewVersion = ((Map<?, ?>) ((List<?>) preview.get("previews")).get(0)).get("newVersion");
            Map<String, Object> reused = client.call("oumv/applyEdit", previewParams);
            expectError(reused, -32001, "an apply reusing its preview's key is -32001");
            checkEquals(deep(reused, "error", "data", "reason"), "idempotency_key_reused",
                    "the refusal names idempotency_key_reused");
            checkEquals(Files.readString(root.resolve(rel)), source, "the refused apply wrote nothing");

            // Two HTTP workers: stdio serves edits one at a time and cannot race.
            int port = freePort();
            Process http = startHttp(adapter, root, port,
                    "--app-url", "http://127.0.0.1:" + app.getAddress().getPort());
            try {
                String host = "127.0.0.1:" + port;
                Object handshake = OumvSpring.Json.parse(
                        rawHttp(port, "POST", "/__oumv/rpc", host, null, null, HANDSHAKE_BODY).body());
                edit.put("sessionId", deep(handshake, "result", "sessionId"));
                edit.put("idempotencyKey", "apply-key");
                edit.put("verify", OumvSpring.map("target", "GET /slow"));
                String request = OumvSpring.Json.stringify(OumvSpring.map(
                        "jsonrpc", "2.0", "id", 1, "method", "oumv/applyEdit", "params", edit));
                java.util.concurrent.Callable<String> send =
                        () -> rawHttp(port, "POST", "/__oumv/rpc", host, null, null, request).body();
                java.util.concurrent.ExecutorService pool = java.util.concurrent.Executors.newFixedThreadPool(2);
                List<java.util.concurrent.Future<String>> replies = pool.invokeAll(List.of(send, send));
                pool.shutdown();
                String first = replies.get(0).get();
                check(first.contains("APPLIED"), "a keyed edit applies (" + first + ")");
                checkEquals(replies.get(1).get(), first, "a concurrent retry gets the same result");
                checkEquals(slowCalls.get(), 1, "the keyed edit ran once");
            } finally {
                http.destroy();
            }
            checkEquals(previewVersion, occ(Files.readString(root.resolve(rel))),
                    "a symbol preview reports the whole file's version");
        } finally {
            app.stop(0);
        }
    }

    static void runQueryPolicy(Client client) throws Exception {
        System.out.println();
        System.out.println("---- §14.2 workspace policy (--no-query)");
        Map<String, Object> handshake = result(client.call("oumv/handshake",
                OumvSpring.map("protocolVersion", "1.10.0")), "policy handshake");
        checkEquals(deep(handshake, "capabilities", "observeQuery", "readOnly"), Boolean.TRUE,
                "policy keeps the capability advertised");
        Map<String, Object> refused = client.call("oumv/query", OumvSpring.map("sql", "SELECT 1"));
        expectError(refused, -32007, "a query under policy is -32007");
        checkEquals(deep(refused, "error", "data", "reason"), "query_disabled",
                "the policy refusal reason is query_disabled");
    }

    public static void main(String[] args) throws Exception {
        if (args.length < 3) {
            System.err.println("usage: Selftest <fixtureRoot> <verifyFile> <OumvSpring.java>");
            System.exit(2);
            return;
        }
        Path root = Paths.get(args[0]).toAbsolutePath().normalize();
        Path verifyFile = Paths.get(args[1]).toAbsolutePath().normalize();
        Path adapter = Paths.get(args[2]).toAbsolutePath().normalize();
        Path classes = root.getParent().resolve("classes");
        Files.createDirectories(classes);

        System.out.println("oumv-java-spring selftest");
        System.out.println("  root=" + root);
        System.out.println("  adapter=" + adapter);
        System.out.println("  verify=" + verifyFile);

        try (Client client = new Client(
                "java", adapter.toString(),
                "--root", root.toString(),
                "--stdio",
                "--verify-file", verifyFile.toString(),
                "--verify-cmd", "javac -d " + quote(classes.toString()) + " {file}",
                "--sandbox-rollback")) {
            // Without the flag the capability must be absent: the sidecar cannot see the
            // application's filter, so it must not promise a rollback it cannot verify.
            try (Client plain = new Client(
                    "java", adapter.toString(),
                    "--root", root.toString(),
                    "--stdio")) {
                Map<String, Object> plainHandshake = result(
                        plain.call("oumv/handshake", OumvSpring.map("protocolVersion", "1.10.0")), "handshake");
                checkEquals(deep(plainHandshake, "capabilities", "verify", "sandboxRollback"), Boolean.FALSE,
                        "without --sandbox-rollback the handshake does not claim verify.sandboxRollback");
            }
            run(client, root);
            runCancel(client);
        }

        // Optional §14.2 block: with a SQLite driver on the classpath the harness sets
        // OUMV_SELFTEST_DB and we prove the read-only query surface end to end.
        String dbPath = System.getenv("OUMV_SELFTEST_DB");
        if (dbPath != null && !dbPath.isBlank()) {
            Path db = Paths.get(dbPath).toAbsolutePath().normalize();
            prepareQueryFixture(db);
            try (Client client = new Client(
                    "java", adapter.toString(),
                    "--root", root.toString(),
                    "--stdio",
                    "--db", "jdbc:sqlite:" + db,
                    "--verify-file", verifyFile.toString(),
                    "--verify-cmd", "javac -d " + quote(classes.toString()) + " {file}")) {
                runQuery(client);
            }
            try (Client client = new Client(
                    "java", adapter.toString(),
                    "--root", root.toString(),
                    "--stdio",
                    "--db", "jdbc:sqlite:" + db,
                    "--no-query")) {
                runQueryPolicy(client);
            }
        }

        runSqlValidator();
        runDispatched(adapter, root);
        runV2JavaHelpers(adapter, root);

        // HTTP binding: Origin allowlist, DNS-rebinding Host guard and reflected CORS.
        runHttpCrossSite(adapter, root);

        System.out.println();
        System.out.println(failures == 0
                ? "selftest PASSED (" + checks + " checks)"
                : "selftest FAILED (" + failures + " of " + checks + " checks failed)");
        System.exit(failures == 0 ? 0 : 1);
    }

    static final String ALLOWED_ORIGIN = "https://allowed.example.test";
    static final String SELFTEST_TOKEN = "selftest-token";
    static final String HANDSHAKE_BODY =
            "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"oumv/handshake\",\"params\":{\"protocolVersion\":\"1.9.0\"}}";

    /** One raw HTTP/1.1 exchange (status, lower-cased headers, body). */
    record HttpReply(int status, Map<String, String> headers, String body) {
        String header(String name) {
            return headers.get(name.toLowerCase(java.util.Locale.ROOT));
        }
    }

    /**
     * Raw socket client: java.net.http refuses to set {@code Host}, and the DNS
     * rebinding case needs exactly that header.
     */
    static HttpReply rawHttp(int port, String method, String path, String host, String origin,
                             String token, String body) throws IOException {
        return rawHttp(port, method, path, host, origin, token, body, null);
    }

    static HttpReply rawHttp(int port, String method, String path, String host, String origin,
                             String token, String body, String contentType) throws IOException {
        try (java.net.Socket socket = new java.net.Socket("127.0.0.1", port)) {
            socket.setSoTimeout(30_000);
            byte[] payload = body == null ? new byte[0] : body.getBytes(StandardCharsets.UTF_8);
            StringBuilder request = new StringBuilder();
            request.append(method).append(' ').append(path).append(" HTTP/1.1\r\n");
            request.append("Host: ").append(host).append("\r\n");
            if (origin != null) {
                request.append("Origin: ").append(origin).append("\r\n");
            }
            if (token != null) {
                request.append("X-OUMV-Session-Token: ").append(token).append("\r\n");
            }
            if ("OPTIONS".equals(method)) {
                request.append("Access-Control-Request-Method: POST\r\n");
                request.append("Access-Control-Request-Headers: content-type\r\n");
            }
            if (body != null) {
                request.append("Content-Type: ").append(contentType == null ? "application/json" : contentType).append("\r\n");
            }
            request.append("Content-Length: ").append(payload.length).append("\r\n");
            request.append("Connection: close\r\n\r\n");
            java.io.OutputStream out = socket.getOutputStream();
            out.write(request.toString().getBytes(StandardCharsets.UTF_8));
            out.write(payload);
            out.flush();
            String raw = new String(socket.getInputStream().readAllBytes(), StandardCharsets.UTF_8);
            int split = raw.indexOf("\r\n\r\n");
            String head = split < 0 ? raw : raw.substring(0, split);
            String rest = split < 0 ? "" : raw.substring(split + 4);
            String[] lines = head.split("\r\n");
            int status = Integer.parseInt(lines[0].split(" ")[1]);
            Map<String, String> headers = new java.util.HashMap<>();
            for (int i = 1; i < lines.length; i++) {
                int colon = lines[i].indexOf(':');
                if (colon > 0) {
                    String key = lines[i].substring(0, colon).trim().toLowerCase(java.util.Locale.ROOT);
                    String value = lines[i].substring(colon + 1).trim();
                    headers.merge(key, value, (a, b) -> a + ", " + b);
                }
            }
            return new HttpReply(status, headers, rest);
        }
    }

    static int freePort() throws IOException {
        try (java.net.ServerSocket socket = new java.net.ServerSocket(0)) {
            return socket.getLocalPort();
        }
    }

    static Process startHttp(Path adapter, Path root, int port, String... extra) throws Exception {
        return startHttp(adapter, root, port, Map.of(), extra);
    }

    static Process startHttp(Path adapter, Path root, int port, Map<String, String> env, String... extra)
            throws Exception {
        List<String> argv = new java.util.ArrayList<>(List.of("java", adapter.toString(),
                "--root", root.toString(), "--port", String.valueOf(port), "--no-descriptor"));
        argv.addAll(List.of(extra));
        ProcessBuilder builder = new ProcessBuilder(argv);
        builder.environment().remove("OUMV_ALLOWED_ORIGINS");
        builder.environment().remove("OUMV_ALLOWED_HOSTS");
        builder.environment().remove("TOKENSAFE_OUMV_AUTH_TOKEN");
        builder.environment().remove("OUMV_TOKEN");
        builder.environment().putAll(env);
        builder.redirectErrorStream(true);
        builder.redirectOutput(ProcessBuilder.Redirect.DISCARD);
        Process process = builder.start();
        long deadline = System.currentTimeMillis() + 60_000;
        while (System.currentTimeMillis() < deadline) {
            try {
                if (rawHttp(port, "GET", "/__oumv/health", "127.0.0.1:" + port, null, null, null).status() == 200) {
                    return process;
                }
            } catch (IOException notYet) {
                // the single-file launcher is still compiling
            }
            if (!process.isAlive()) {
                break;
            }
            Thread.sleep(200);
        }
        process.destroyForcibly();
        throw new IllegalStateException("HTTP sidecar on port " + port + " did not start");
    }

    static void runHttpCrossSite(Path adapter, Path root) throws Exception {
        System.out.println();
        System.out.println("---- HTTP cross-site guard (Origin / Host / CORS)");
        int port = freePort();
        Process open = startHttp(adapter, root, port,
                "--allowed-origins", ALLOWED_ORIGIN, "--allowed-hosts", "dev.example.test");
        try {
            String host = "127.0.0.1:" + port;
            String rpc = "/__oumv/rpc";

            HttpReply foreign = rawHttp(port, "POST", rpc, host, "https://evil.example", null, HANDSHAKE_BODY);
            checkEquals(foreign.status(), 403, "foreign Origin POST is 403");
            checkEquals(foreign.header("Access-Control-Allow-Origin"), null, "foreign Origin POST carries no CORS header");
            check(foreign.body().contains("origin_not_allowed"), "foreign Origin refusal reason is origin_not_allowed");

            HttpReply foreignPreflight = rawHttp(port, "OPTIONS", rpc, host, "https://evil.example", null, null);
            checkEquals(foreignPreflight.status(), 403, "foreign Origin preflight is 403");
            checkEquals(foreignPreflight.header("Access-Control-Allow-Origin"), null,
                    "foreign Origin preflight carries no CORS header");

            HttpReply nullOrigin = rawHttp(port, "POST", rpc, host, "null", null, HANDSHAKE_BODY);
            checkEquals(nullOrigin.status(), 403, "Origin: null is 403");

            HttpReply lookalike = rawHttp(port, "POST", rpc, host, "http://localhost.evil.example", null, HANDSHAKE_BODY);
            checkEquals(lookalike.status(), 403, "Origin localhost.evil.example is 403");

            for (String origin : List.of("http://localhost:5173", "http://127.0.0.1:3000",
                    "https://app.localhost", "http://[::1]:8080")) {
                HttpReply loop = rawHttp(port, "POST", rpc, host, origin, null, HANDSHAKE_BODY);
                checkEquals(loop.status(), 200, "loopback Origin " + origin + " POST is 200");
                checkEquals(loop.header("Access-Control-Allow-Origin"), origin, "loopback Origin " + origin + " is reflected");
            }
            HttpReply loopPreflight = rawHttp(port, "OPTIONS", rpc, host, "http://localhost:5173", null, null);
            checkEquals(loopPreflight.status(), 204, "loopback Origin preflight is 204");
            checkEquals(loopPreflight.header("Access-Control-Allow-Origin"), "http://localhost:5173",
                    "loopback preflight reflects the origin");
            checkEquals(loopPreflight.header("Vary"), "Origin", "loopback preflight sends Vary: Origin");

            HttpReply noOrigin = rawHttp(port, "POST", rpc, host, null, null, HANDSHAKE_BODY);
            checkEquals(noOrigin.status(), 200, "no-Origin POST is 200");
            checkEquals(noOrigin.header("Access-Control-Allow-Origin"), null, "no-Origin POST has no CORS header");

            HttpReply allowed = rawHttp(port, "POST", rpc, host, ALLOWED_ORIGIN, null, HANDSHAKE_BODY);
            checkEquals(allowed.status(), 200, "allowlisted Origin POST is 200");
            checkEquals(allowed.header("Access-Control-Allow-Origin"), ALLOWED_ORIGIN, "allowlisted Origin is reflected");
            HttpReply allowedPreflight = rawHttp(port, "OPTIONS", rpc, host, ALLOWED_ORIGIN, null, null);
            checkEquals(allowedPreflight.status(), 204, "allowlisted Origin preflight is 204");

            HttpReply rebound = rawHttp(port, "POST", rpc, "evil.example", null, null, HANDSHAKE_BODY);
            checkEquals(rebound.status(), 403, "Host: evil.example without a token is 403");
            check(rebound.body().contains("host_not_allowed"), "Host refusal reason is host_not_allowed");
            HttpReply reboundHealth = rawHttp(port, "GET", "/__oumv/health", "evil.example", null, null, null);
            checkEquals(reboundHealth.status(), 403, "Host: evil.example on /__oumv/health is 403");
            HttpReply allowedHost = rawHttp(port, "POST", rpc, "dev.example.test:" + port, null, null, HANDSHAKE_BODY);
            checkEquals(allowedHost.status(), 200, "allowlisted Host is 200");
            HttpReply localhostHost = rawHttp(port, "POST", rpc, "localhost:" + port, null, null, HANDSHAKE_BODY);
            checkEquals(localhostHost.status(), 200, "Host: localhost is 200");
        } finally {
            open.destroy();
            open.waitFor();
        }

        int tokenPort = freePort();
        Process guarded = startHttp(adapter, root, tokenPort, "--token", SELFTEST_TOKEN);
        try {
            HttpReply withToken = rawHttp(tokenPort, "POST", "/__oumv/rpc", "evil.example", null,
                    SELFTEST_TOKEN, HANDSHAKE_BODY);
            checkEquals(withToken.status(), 200, "Host: evil.example with a token is 200");
            HttpReply missingToken = rawHttp(tokenPort, "POST", "/__oumv/rpc", "evil.example", null,
                    null, HANDSHAKE_BODY);
            checkEquals(missingToken.status(), 401, "token sidecar still answers 401 without the token");
            HttpReply unauthPlain = rawHttp(tokenPort, "POST", "/__oumv/rpc", "127.0.0.1:" + tokenPort, null,
                    null, "{}", "text/plain");
            checkEquals(unauthPlain.status(), 401, "unauthenticated non-JSON POST is 401, not 415");
            HttpReply authSubstringCt = rawHttp(tokenPort, "POST", "/__oumv/rpc", "127.0.0.1:" + tokenPort, null,
                    SELFTEST_TOKEN, HANDSHAKE_BODY, "text/plain; application/json");
            checkEquals(authSubstringCt.status(), 415, "substring application/json Content-Type is 415");
            HttpReply authCharsetCt = rawHttp(tokenPort, "POST", "/__oumv/rpc", "127.0.0.1:" + tokenPort, null,
                    SELFTEST_TOKEN, HANDSHAKE_BODY, "application/json; charset=utf-8");
            checkEquals(authCharsetCt.status(), 200, "application/json; charset=utf-8 is 200");
            HttpReply foreignWithToken = rawHttp(tokenPort, "POST", "/__oumv/rpc", "127.0.0.1:" + tokenPort,
                    "https://evil.example", SELFTEST_TOKEN, HANDSHAKE_BODY);
            checkEquals(foreignWithToken.status(), 403, "foreign Origin is 403 even with a token");
        } finally {
            guarded.destroy();
            guarded.waitFor();
        }

        runHttpEnvToken(adapter, root);
    }

    /** The session token arrives in the environment (never on argv); --token still wins. */
    static void runHttpEnvToken(Path adapter, Path root) throws Exception {
        String rpc = "/__oumv/rpc";
        checkEquals(OumvSpring.Options.envToken(Map.of("OUMV_TOKEN", "php-style")), "php-style",
                "OUMV_TOKEN is the fallback token variable");
        checkEquals(OumvSpring.Options.envToken(Map.of("TOKENSAFE_OUMV_AUTH_TOKEN", "a", "OUMV_TOKEN", "b")), "a",
                "TOKENSAFE_OUMV_AUTH_TOKEN wins over OUMV_TOKEN");
        checkEquals(OumvSpring.Options.envToken(Map.of("TOKENSAFE_OUMV_AUTH_TOKEN", "  ")), null,
                "a blank token variable is ignored");

        int envPort = freePort();
        Process fromEnv = startHttp(adapter, root, envPort, Map.of("TOKENSAFE_OUMV_AUTH_TOKEN", "env-token"));
        try {
            String host = "127.0.0.1:" + envPort;
            HttpReply missing = rawHttp(envPort, "POST", rpc, host, null, null, HANDSHAKE_BODY);
            checkEquals(missing.status(), 401, "env token: request without the token is 401");
            HttpReply wrong = rawHttp(envPort, "POST", rpc, host, null, "wrong", HANDSHAKE_BODY);
            checkEquals(wrong.status(), 401, "env token: wrong token is 401");
            HttpReply ok = rawHttp(envPort, "POST", rpc, host, null, "env-token", HANDSHAKE_BODY);
            checkEquals(ok.status(), 200, "env token: matching token is 200");
        } finally {
            fromEnv.destroy();
            fromEnv.waitFor();
        }

        int flagPort = freePort();
        Process flagWins = startHttp(adapter, root, flagPort, Map.of("TOKENSAFE_OUMV_AUTH_TOKEN", "env-token"),
                "--token", "flag-token");
        try {
            String host = "127.0.0.1:" + flagPort;
            HttpReply envOnly = rawHttp(flagPort, "POST", rpc, host, null, "env-token", HANDSHAKE_BODY);
            checkEquals(envOnly.status(), 401, "--token wins: the env token is refused");
            HttpReply flag = rawHttp(flagPort, "POST", rpc, host, null, "flag-token", HANDSHAKE_BODY);
            checkEquals(flag.status(), 200, "--token wins: the flag token is 200");
        } finally {
            flagWins.destroy();
            flagWins.waitFor();
        }
    }

    static void run(Client client, Path root) throws Exception {
        // ---- handshake -------------------------------------------------
        Map<String, Object> handshake = client.call("oumv/handshake", OumvSpring.map("protocolVersion", "1.0.0"));
        Map<String, Object> handshakeResult = result(handshake, "handshake");
        check("1.11.0".equals(handshakeResult.get("protocolVersion")), "handshake serves protocol 1.11.0");
        check("backend".equals(handshakeResult.get("profile")), "handshake profile is backend");
        check(handshakeResult.get("sessionId") instanceof String, "handshake issues a sessionId");
        String sessionId = String.valueOf(handshakeResult.get("sessionId"));
        checkEquals(deep(handshakeResult, "capabilities", "observe", "levels"), List.of("L0", "L1", "L2", "L3"),
                "without --app-url the handshake advertises L0-L3 (no L4)");
        checkEquals(deep(handshakeResult, "capabilities", "understand", "causality"), Boolean.FALSE,
                "without --app-url the handshake does not claim causality");
        checkEquals(deep(handshakeResult, "capabilities", "mutate", "inlineVerify"), Boolean.TRUE,
                "the handshake advertises mutate.inlineVerify (wire 1.7.0)");
        checkEquals(deep(handshakeResult, "capabilities", "verify", "sandboxRollback"), true,
                "the sidecar advertises verify.sandboxRollback through the app filter");

        // ---- observe L0/L1 ---------------------------------------------
        Map<String, Object> l0 = result(client.call("oumv/observe", OumvSpring.map("level", "L0")), "observe L0");
        check("L0".equals(l0.get("level")), "observe L0 level echo");
        check("json".equals(l0.get("format")), "observe L0 format is json");
        checkEquals(deep(l0, "data", "framework"), "spring", "observe L0 framework=spring");
        int activeRoutes = ((Number) deep(l0, "data", "activeRoutes")).intValue();
        // 18 = 17 application routes + POST /__oumv_sandbox_probe (SandboxProbeController,
        // added to the fixture for the verify-sandbox-rolls-back certification case).
        checkEquals(activeRoutes, 18, "observe L0 activeRoutes is the scanned route count (18)");

        Map<String, Object> l1 = result(client.call("oumv/observe", OumvSpring.map("level", "L1")), "observe L1");
        Object routes = deep(l1, "data", "routes");
        check(routes instanceof List && ((List<?>) routes).size() == 18, "observe L1 returns 18 routes");
        check(hasRoute((List<?>) routes, "POST", "/__oumv_sandbox_probe", "SandboxProbeController#probe"),
                "observe L1 lists the sandbox probe route POST /__oumv_sandbox_probe");
        check(routes instanceof List && ((List<?>) routes).size() == ((List<?>) deep(l1, "data", "endpoints")).size(),
                "observe L1 routes and endpoints arrays agree");
        check(hasRoute((List<?>) routes, "GET", "/api/products/{id}", "ProductController#get"),
                "observe L1 resolves a {id} template route to Class#method");
        check(hasRoute((List<?>) routes, "POST", "/api/v1/orders/{orderId}/cancel", "OrderController#cancel"),
                "observe L1 resolves a multi-segment base path plus @RequestMapping(method=...)");
        check(!hasRoute((List<?>) routes, "GET", "/fake/not-a-route", null),
                "observe L1 ignores @GetMapping on a non-controller class");
        check(!hasRoute((List<?>) routes, "GET", "/commented-out", null),
                "observe L1 ignores annotations inside comments");

        Map<String, Object> page = result(client.call("oumv/observe", OumvSpring.map("level", "L1", "limit", 1)),
                "observe L1 paginated");
        checkEquals(deep(page, "data", "hasMore"), Boolean.TRUE, "observe L1 limit=1 reports hasMore=true");
        check(deep(page, "data", "nextCursor") != null, "observe L1 limit=1 returns nextCursor");

        // ---- observe L2/L3 ---------------------------------------------
        Map<String, Object> l2 = result(client.call("oumv/observe",
                OumvSpring.map("level", "L2", "target", "GET /api/products/{id}")), "observe L2");
        checkEquals(deep(l2, "data", "target"), "GET /api/products/{id}", "observe L2 echoes data.target");
        checkEquals(deep(l2, "data", "handler"), "ProductController#get", "observe L2 resolves the handler");
        checkEquals(deep(l2, "data", "evidence", "provenance"), "static", "observe L2 carries static evidence");

        Map<String, Object> l3 = result(client.call("oumv/observe",
                OumvSpring.map("level", "L3", "target", "GET /api/products/{id}")), "observe L3");
        String l3Version = String.valueOf(deep(l3, "data", "version"));
        check(l3Version.matches("sha256:[0-9a-f]{64}"), "observe L3 version is sha256 of the whole file");
        check(String.valueOf(deep(l3, "data", "source")).contains("@GetMapping"),
                "observe L3 source includes the handler annotation");

        // ---- getSource --------------------------------------------------
        Map<String, Object> source = result(client.call("oumv/getSource",
                OumvSpring.map("path", "sandbox/SymbolTarget.java")), "getSource");
        check(String.valueOf(source.get("source")).contains("return 41"), "getSource returns file bytes");
        String symbolVersion = String.valueOf(source.get("version"));
        check(symbolVersion.equals(l3Version) || symbolVersion.matches("sha256:[0-9a-f]{64}"),
                "getSource version is a sha256 token");

        Map<String, Object> unchanged = result(client.call("oumv/getSource",
                OumvSpring.map("path", "sandbox/SymbolTarget.java", "ifVersion", symbolVersion)), "getSource ifVersion");
        checkEquals(unchanged.get("unchanged"), Boolean.TRUE, "getSource ifVersion returns unchanged=true");
        check(!unchanged.containsKey("source"), "getSource ifVersion omits source bytes");

        expectError(client.call("oumv/getSource",
                OumvSpring.map("path", "sandbox/SymbolTarget.java", "symbol", "NoSuchSymbol")), -32009,
                "getSource unknown symbol is -32009");
        expectError(client.call("oumv/getSource", OumvSpring.map("path", "../../etc/passwd")), -32003,
                "getSource path traversal is -32003");
        Path envLink = root.resolve(".env");
        Files.deleteIfExists(envLink);
        Files.createSymbolicLink(envLink, root.resolve("sandbox/SymbolTarget.java"));
        expectError(client.call("oumv/getSource", OumvSpring.map("path", ".env")), -32003,
                "getSource symlink named .env is -32003");
        expectError(client.call("oumv/applyEdit", OumvSpring.map("path", ".env", "replacement", "x")), -32003,
                "applyEdit symlink named .env is -32003");
        Files.deleteIfExists(envLink);
        expectError(client.call("oumv/getSource", OumvSpring.map("path", "sandbox/Missing.java")), -32009,
                "getSource missing file is -32009");

        Map<String, Object> window = result(client.call("oumv/getSource",
                OumvSpring.map("path", "sandbox/SymbolTarget.java", "startLine", 2, "endLine", 2)), "getSource window");
        checkEquals(window.get("source"), "    int value() {", "getSource startLine/endLine window is 1-based inclusive");
        checkEquals(window.get("version"), source.get("version"), "windowed getSource keeps the whole-file version");

        // ---- applyEdit: create + patch ---------------------------------
        Map<String, Object> created = result(client.call("oumv/applyEdit",
                OumvSpring.map("path", "sandbox/SelftestCreated.java", "replacement", "package x;\n", "mode", "create")),
                "applyEdit create");
        checkEquals(created.get("created"), Boolean.TRUE, "applyEdit create reports created=true");
        checkEquals(created.get("newVersion"), occ("package x;\n"), "applyEdit create newVersion matches bytes");

        expectError(client.call("oumv/applyEdit",
                OumvSpring.map("path", "sandbox/SelftestCreated.java", "replacement", "package y;\n", "mode", "create")),
                -32001, "applyEdit create over an existing file is -32001");
        expectError(client.call("oumv/applyEdit",
                OumvSpring.map("path", "sandbox/SelftestVersioned.java", "replacement", "package y;\n",
                        "expectedVersion", occ("package x;\n"), "mode", "create")),
                -32011, "applyEdit create with expectedVersion is -32011");

        // P0: mode defaulted to replace, so a symbol edit used to overwrite the file.
        expectError(client.call("oumv/applyEdit",
                OumvSpring.map("path", "sandbox/SymbolTarget.java", "symbol", "value",
                        "replacement", "    int value() { return 2; }\n",
                        "expectedVersion", source.get("version"))),
                -32602, "applyEdit symbol without mode is -32602");
        expectError(client.call("oumv/applyEdit",
                OumvSpring.map("path", "sandbox/SymbolTarget.java", "mode", "replace", "symbol", "value",
                        "replacement", "    int value() { return 2; }\n",
                        "expectedVersion", source.get("version"))),
                -32602, "applyEdit symbol with mode=replace is -32602");
        expectError(client.call("oumv/previewEdit",
                OumvSpring.map("path", "sandbox/SymbolTarget.java", "symbol", "value",
                        "replacement", "    int value() { return 2; }\n",
                        "expectedVersion", source.get("version"))),
                -32602, "previewEdit symbol without mode is -32602");

        Map<String, Object> patched = result(client.call("oumv/applyEdit",
                OumvSpring.map("path", "sandbox/SelftestCreated.java", "expectedVersion", occ("package x;\n"),
                        "mode", "patch",
                        "hunks", List.of(OumvSpring.map("target", "package x;", "replacement", "package z;")))),
                "applyEdit patch");
        checkEquals(patched.get("hunksApplied"), 1L, "applyEdit patch reports hunksApplied=1");
        checkEquals(patched.get("newVersion"), occ("package z;\n"), "applyEdit patch newVersion matches spliced bytes");

        expectError(client.call("oumv/applyEdit",
                OumvSpring.map("path", "sandbox/SelftestCreated.java", "expectedVersion", occ("package z;\n"),
                        "mode", "patch",
                        "hunks", List.of(OumvSpring.map("target", "does-not-exist", "replacement", "x")))),
                -32009, "applyEdit patch target missing is -32009");

        result(client.call("oumv/applyEdit",
                OumvSpring.map("path", "sandbox/SelftestDup.java", "replacement", "same\nsame\n", "mode", "create")),
                "create duplicate target file");
        Map<String, Object> ambiguous = client.call("oumv/applyEdit",
                OumvSpring.map("path", "sandbox/SelftestDup.java", "expectedVersion", occ("same\nsame\n"),
                        "mode", "patch",
                        "hunks", List.of(OumvSpring.map("target", "same", "replacement", "other"))));
        expectError(ambiguous, -32011, "applyEdit patch ambiguous target is -32011");
        checkEquals(deep(ambiguous, "error", "data", "reason"), "target_not_unique",
                "ambiguous patch error reason is target_not_unique");
        checkEquals(deep(ambiguous, "error", "data", "count"), 2L, "ambiguous patch reports count=2");
        checkEquals(deep(ambiguous, "error", "data", "lines"), List.of(1L, 2L),
                "ambiguous patch reports occurrence lines [1, 2]");

        // ---- applyEdit: -32009 hints + inline verify (wire 1.7.0) ------
        String nearestText = "class SelftestNearest {\n    int value() {\n"
                + "        return 1; // expected\n    }\n}\n";
        result(client.call("oumv/applyEdit",
                OumvSpring.map("path", "sandbox/SelftestNearest.java", "replacement", nearestText, "mode", "create")),
                "create nearest-hint file");
        Map<String, Object> nearestMiss = client.call("oumv/applyEdit",
                OumvSpring.map("path", "sandbox/SelftestNearest.java", "expectedVersion", occ(nearestText),
                        "mode", "patch",
                        "hunks", List.of(OumvSpring.map("target", "        return 7; // wanted",
                                "replacement", "        return 8; // wanted"))));
        expectError(nearestMiss, -32009, "a hunk target that is nowhere is -32009");
        checkEquals(deep(nearestMiss, "error", "data", "reason"), "target_not_found",
                "missing-target reason is target_not_found");
        Object nearest = deep(nearestMiss, "error", "data", "nearest");
        check(nearest instanceof List && !((List<?>) nearest).isEmpty(),
                "wire 1.7.0: a missing target reports the nearest resembling lines");
        checkEquals(nearest instanceof List && !((List<?>) nearest).isEmpty()
                ? ((Map<?, ?>) ((List<?>) nearest).get(0)).get("line") : null, 3L,
                "nearest names the return line (3)");
        Object missWindow = deep(nearestMiss, "error", "data", "suggestedWindow");
        check(missWindow instanceof Map
                && ((Number) ((Map<?, ?>) missWindow).get("startLine")).intValue() <= 3
                && ((Number) ((Map<?, ?>) missWindow).get("endLine")).intValue() >= 3,
                "wire 1.7.0: the suggestedWindow brackets the nearest match");

        Map<String, Object> windowMiss = client.call("oumv/applyEdit",
                OumvSpring.map("path", "sandbox/SelftestNearest.java", "expectedVersion", occ(nearestText),
                        "mode", "patch",
                        "hunks", List.of(OumvSpring.map("target", "        return 1; // expected",
                                "replacement", "        return 2; // expected",
                                "startLine", 1, "endLine", 2))));
        expectError(windowMiss, -32009, "a target outside the requested window is -32009");
        Object occurrences = deep(windowMiss, "error", "data", "occurrences");
        check(occurrences instanceof List && ((List<?>) occurrences).size() == 1
                && ((Map<?, ?>) ((List<?>) occurrences).get(0)).get("line").equals(3L),
                "wire 1.7.0: a window miss names where the target really is (line 3)");
        check(deep(windowMiss, "error", "data", "suggestedWindow") instanceof Map,
                "wire 1.7.0: a window miss suggests the window that would contain the target");

        Map<String, Object> inlineVerified = result(client.call("oumv/applyEdit",
                OumvSpring.map("path", "sandbox/SelftestNearest.java", "expectedVersion", occ(nearestText),
                        "mode", "patch",
                        "hunks", List.of(OumvSpring.map("target", "        return 1; // expected",
                                "replacement", "        return 2; // expected")),
                        "verify", OumvSpring.map("target", "GET /api/products", "action", "conformance-probe"))),
                "applyEdit inline verify");
        checkEquals(inlineVerified.get("status"), "APPLIED", "inline verify still reports APPLIED");
        checkEquals(deep(inlineVerified, "verify", "status"), "passed",
                "inline verify runs the configured verification command in-process");
        check(inlineVerified.get("verifyError") == null, "a passing inline verify carries no verifyError");

        Map<String, Object> inlineVerifyError = result(client.call("oumv/applyEdit",
                OumvSpring.map("path", "sandbox/SelftestNearest.java",
                        "expectedVersion", inlineVerified.get("newVersion"), "mode", "patch",
                        "hunks", List.of(OumvSpring.map("target", "        return 2; // expected",
                                "replacement", "        return 3; // expected")),
                        "verify", OumvSpring.map("target", ""))),
                "applyEdit inline verify error");
        checkEquals(inlineVerifyError.get("status"), "APPLIED",
                "an unverifiable edit is never rolled back");
        check(inlineVerifyError.get("verify") == null, "a verify dispatch error reports no verdict");
        checkEquals(deep(inlineVerifyError, "verifyError", "code"), -32602L,
                "wire 1.7.0: verifyError carries the dispatch error code");
        checkEquals(deep(inlineVerifyError, "verifyError", "data", "reason"), "target_required",
                "verifyError carries the dispatch error data");
        String afterVerifyError = String.valueOf(result(client.call("oumv/getSource",
                OumvSpring.map("path", "sandbox/SelftestNearest.java")), "getSource after verify error")
                .get("source"));
        check(afterVerifyError.contains("return 3; // expected"),
                "the edit stays applied on disk after a verify error");
        expectError(client.call("oumv/applyEdit",
                OumvSpring.map("path", "sandbox/SelftestNearest.java",
                        "expectedVersion", inlineVerifyError.get("newVersion"),
                        "mode", "patch", "verify", "not-an-object",
                        "hunks", List.of(OumvSpring.map("target", "return 3; // expected",
                                "replacement", "return 4; // expected")))),
                -32602, "a non-object verify is -32602 before any edit");
        String unchangedAfterMalformedVerify = String.valueOf(result(client.call("oumv/getSource",
                OumvSpring.map("path", "sandbox/SelftestNearest.java")), "getSource after malformed verify")
                .get("source"));
        check(unchangedAfterMalformedVerify.contains("return 3; // expected"),
                "a malformed verify never writes the edit");

        Map<String, Object> batchWithVerify = client.call("oumv/applyEdit",
                OumvSpring.map("edits", List.of(
                        OumvSpring.map("path", "sandbox/SelftestBatchA.java", "mode", "create",
                                "replacement", "class SelftestBatchA {}\n"),
                        OumvSpring.map("path", "sandbox/SelftestBatchB.java", "mode", "create",
                                "replacement", "class SelftestBatchB {}\n")),
                        "verify", OumvSpring.map("target", "GET /api/products")));
        expectError(batchWithVerify, -32011, "wire 1.7.0: a batch that also asks for verify is -32011");
        checkEquals(deep(batchWithVerify, "error", "data", "reason"), "verify_not_batchable",
                "batch+verify reason is verify_not_batchable");
        check(!Files.exists(root.resolve("sandbox/SelftestBatchA.java"))
                && !Files.exists(root.resolve("sandbox/SelftestBatchB.java")),
                "a refused batch writes no bytes");

        Map<String, Object> batchWithoutVerify = result(client.call("oumv/applyEdit",
                OumvSpring.map("edits", List.of(
                        OumvSpring.map("path", "sandbox/SelftestBatchA.java", "mode", "create",
                                "replacement", "class SelftestBatchA {}\n"),
                        OumvSpring.map("path", "sandbox/SelftestBatchB.java", "mode", "create",
                                "replacement", "class SelftestBatchB {}\n")))),
                "applyEdit batch without verify");
        checkEquals(batchWithoutVerify.get("status"), "APPLIED", "a batch without verify still applies");
        check(Files.isRegularFile(root.resolve("sandbox/SelftestBatchA.java"))
                && Files.isRegularFile(root.resolve("sandbox/SelftestBatchB.java")),
                "the accepted batch wrote both files");

        // ---- applyEdit: replace guards ---------------------------------
        Map<String, Object> editSource = result(client.call("oumv/getSource",
                OumvSpring.map("path", "sandbox/EditTarget.java")), "getSource edit target");
        String editVersion = String.valueOf(editSource.get("version"));

        Map<String, Object> applied = result(client.call("oumv/applyEdit",
                OumvSpring.map("path", "sandbox/EditTarget.java", "replacement", "value = 3\n",
                        "expectedVersion", editVersion)),
                "applyEdit replace");
        checkEquals(applied.get("status"), "APPLIED", "applyEdit replace APPLIED");
        checkEquals(applied.get("newVersion"), occ("value = 3\n"), "applyEdit replace newVersion matches content");
        check(String.valueOf(applied.get("backupPath")).contains("/.tokensafe/backups/"),
                "applyEdit writes a backup under .tokensafe/backups");
        check(Files.isRegularFile(Paths.get(String.valueOf(applied.get("backupPath")))),
                "backup file exists on disk");

        Map<String, Object> conflict = client.call("oumv/applyEdit",
                OumvSpring.map("path", "sandbox/EditTarget.java", "replacement", "value = 4\n",
                        "expectedVersion", editVersion));
        expectError(conflict, -32001, "stale expectedVersion is -32001");
        checkEquals(deep(conflict, "error", "data", "expectedVersion"), editVersion,
                "conflict carries data.expectedVersion");
        checkEquals(deep(conflict, "error", "data", "actualVersion"), occ("value = 3\n"),
                "conflict carries data.actualVersion");

        expectError(client.call("oumv/applyEdit",
                OumvSpring.map("path", "sandbox/EditTarget.java", "replacement", "value = 4\n")),
                -32011, "missing expectedVersion is -32011");
        expectError(client.call("oumv/applyEdit",
                OumvSpring.map("path", "sandbox/EditTarget.java", "replacement", "def broken(:\n  pass\n",
                        "expectedVersion", occ("value = 3\n"))),
                -32002, "unbalanced replacement is -32002");
        expectError(client.call("oumv/applyEdit",
                OumvSpring.map("path", "../outside.txt", "replacement", "x", "expectedVersion", editVersion)),
                -32003, "applyEdit path traversal is -32003");
        expectError(client.call("oumv/applyEdit",
                OumvSpring.map("path", "sandbox/Missing.java", "replacement", "x", "expectedVersion", editVersion)),
                -32009, "applyEdit missing file is -32009");
        expectError(client.call("oumv/applyEdit",
                OumvSpring.map("path", "sandbox/EditTarget.java", "replacement", "x",
                        "expectedVersion", editVersion, "mode", "splice")),
                -32006, "applyEdit unknown mode is -32006");

        // ---- applyEdit: symbol / delete / rename ----------------------
        String symbolFileVersion = String.valueOf(result(client.call("oumv/getSource",
                OumvSpring.map("path", "sandbox/SymbolTarget.java")), "symbol file version").get("version"));
        Map<String, Object> symbolEdit = result(client.call("oumv/applyEdit",
                OumvSpring.map("path", "sandbox/SymbolTarget.java", "symbol", "value",
                        "replacement", "    int value() {\n        return 42;\n    }",
                        "expectedVersion", symbolFileVersion, "mode", "symbol")),
                "applyEdit symbol");
        checkEquals(symbolEdit.get("symbol"), "value", "symbol edit echoes the symbol");
        String symbolFile = Files.readString(Paths.get(root.resolve("sandbox/SymbolTarget.java").toString()));
        checkEquals(symbolFile, "class SymbolTarget {\n    int value() {\n        return 42;\n    }\n}\n",
                "symbol edit preserves the rest of the file byte for byte");
        checkEquals(symbolEdit.get("newVersion"), occ(symbolFile), "symbol edit newVersion matches the file");

        expectError(client.call("oumv/applyEdit",
                OumvSpring.map("path", "sandbox/DeleteTarget.java", "expectedVersion", occ("value = 1\n"),
                        "replacement", "x", "mode", "delete")),
                -32011, "delete with replacement is -32011");
        Map<String, Object> deleted = result(client.call("oumv/applyEdit",
                OumvSpring.map("path", "sandbox/DeleteTarget.java", "expectedVersion", occ("value = 1\n"),
                        "mode", "delete")),
                "delete");
        checkEquals(deleted.get("deleted"), Boolean.TRUE, "delete reports deleted=true");
        check(!Files.exists(root.resolve("sandbox/DeleteTarget.java")), "delete removed the file");

        Map<String, Object> renamed = result(client.call("oumv/applyEdit",
                OumvSpring.map("path", "sandbox/RenameSource.java", "renameTo", "sandbox/RenameTarget.java",
                        "expectedVersion", occ("value = 2\n"), "mode", "rename")),
                "rename");
        checkEquals(renamed.get("newPath"), "sandbox/RenameTarget.java", "rename reports newPath");
        check(Files.isRegularFile(root.resolve("sandbox/RenameTarget.java")), "rename moved the file");

        // ---- build: §14.3 allowlist --------------------------------------
        expectError(client.call("oumv/build", OumvSpring.map("command", "echo not-listed")),
                -32003, "build command outside the allowlist is -32003");
        Map<String, Object> failingBuild = result(client.call("oumv/build",
                OumvSpring.map("command", "false")), "build false");
        checkEquals(failingBuild.get("status"), "failed", "baseline `false` reports failed");
        Map<String, Object> allowlistedBuild = result(client.call("oumv/build",
                OumvSpring.map("command", "echo allowlisted-build")), "build allowlisted");
        checkEquals(allowlistedBuild.get("status"), "passed", "allowlisted command runs");

        // ---- verify -----------------------------------------------------
        Map<String, Object> verify = result(client.call("oumv/verify",
                OumvSpring.map("target", "GET /api/products", "action", "conformance-probe")), "verify");
        checkEquals(verify.get("status"), "passed", "verify passes on a compilable probe file");
        check(deep(verify, "timings", "t_total_ms") instanceof Number, "verify reports real timings");
        check(deep(verify, "scope", "checked") instanceof List
                && !((List<?>) deep(verify, "scope", "checked")).isEmpty(), "verify states scope.checked");
        check(deep(verify, "scope", "notExecuted") instanceof List
                && !((List<?>) deep(verify, "scope", "notExecuted")).isEmpty(), "verify states scope.notExecuted");
        checkEquals(deep(verify, "diff", "dispatch"), "none", "verify never claims a dispatch it did not perform");

        Map<String, Object> sandboxVerify = client.call("oumv/verify",
                OumvSpring.map("target", "GET /api/products", "sandbox", OumvSpring.map("mode", "rollback")));
        checkEquals(deep(sandboxVerify, "result", "rollbackStatus"), "unverified",
                "a sandbox verify without the app filter reports unverified, not a fake rollback");
        checkEquals(deep(sandboxVerify, "result", "rolledBack"), false,
                "no observed rollback means rolledBack=false");

        Map<String, Object> steps = result(client.call("oumv/verify",
                OumvSpring.map("target", "GET /api/products",
                        "steps", List.of(
                                OumvSpring.map("target", "GET /api/products", "action", "conformance-probe"),
                                OumvSpring.map("target", "GET /api/products", "action", "conformance-probe")))),
                "verify steps");
        check(steps.get("steps") instanceof List && ((List<?>) steps.get("steps")).size() == 2,
                "verify multi-step returns one entry per step");

        // ---- understand -------------------------------------------------
        Map<String, Object> impact = result(client.call("oumv/understand",
                OumvSpring.map("query", "impact", "target", "GET /api/products")), "understand impact");
        checkEquals(deep(impact, "impact", "target"), "GET /api/products", "impact echoes the target");
        checkEquals(deep(impact, "impact", "evidence", "provenance"), "static", "impact evidence is static");
        check(String.valueOf(deep(impact, "impact", "affectedSymbols")).contains("ProductController#list"),
                "impact lists the handler and its static referrers");

        Map<String, Object> causality = result(client.call("oumv/understand",
                OumvSpring.map("query", "causality", "target", "GET /api/products")), "understand causality");
        checkEquals(deep(causality, "causality", "observed"), Boolean.FALSE,
                "causality is observed=false (no live traces)");
        check(deep(causality, "causality", "note") instanceof String,
                "without --app-url causality explains what evidence is missing");
        expectError(client.call("oumv/understand", OumvSpring.map("query", "signals", "target", "x")), -32006,
                "unknown understand query is -32006");

        // ---- guards / sessions / unsupported ---------------------------
        expectError(client.call("oumv/observe", OumvSpring.map("level", "L9")), -32006,
                "observe unknown level is -32006");
        expectError(client.call("oumv/observe", OumvSpring.map("level", "L4")), -32006,
                "without --app-url observe L4 is honestly unsupported");
        expectError(client.call("oumv/handshake", OumvSpring.map("protocolVersion", "9.9.9")), -32006,
                "handshake rejects MAJOR 9");
        Map<String, Object> futureMinor = result(client.call("oumv/handshake",
                OumvSpring.map("protocolVersion", "1.2.0")), "handshake 1.2.0");
        check(futureMinor.get("sessionId") instanceof String, "handshake accepts an earlier MINOR (1.2.0)");
        Map<String, Object> badSession = client.call("oumv/observe",
                OumvSpring.map("level", "L1", "sessionId", "sess-unknown"));
        expectError(badSession, -32011, "unknown session is -32011");
        checkEquals(deep(badSession, "error", "data", "reason"), "session_expired",
                "unknown session reason is session_expired");

        // ---- §3.2 per-session budget (wire 1.9.0) ----------------------
        Map<String, Object> limited = result(client.call("oumv/handshake",
                OumvSpring.map("protocolVersion", "1.10.0", "rateLimitRequests", 3)), "handshake limited");
        checkEquals(deep(limited, "capabilities", "sessions", "rateLimit"), Boolean.TRUE,
                "the handshake advertises sessions.rateLimit");
        check(((Number) deep(limited, "rateLimit", "requests")).intValue() == 3,
                "the handshake grants the requested budget of 3");
        String limitedSession = String.valueOf(limited.get("sessionId"));
        for (int request = 0; request < 3; request++) {
            result(client.call("oumv/observe", OumvSpring.map("level", "L0", "sessionId", limitedSession)),
                    "observe within the budget");
        }
        Map<String, Object> refused = client.call("oumv/observe",
                OumvSpring.map("level", "L0", "sessionId", limitedSession));
        expectError(refused, -32012, "the fourth request in a budget of three is -32012");
        checkEquals(deep(refused, "error", "data", "reason"), "rate_limited",
                "the refusal reason is rate_limited");
        check(((Number) deep(refused, "error", "data", "retryAfterMs")).intValue() > 0,
                "the refusal carries a positive retryAfterMs");
        expectError(client.call("oumv/nonexistentMethod", OumvSpring.map()), -32601,
                "unknown method is -32601");

        Map<String, Object> disconnect = result(client.call("oumv/disconnect",
                OumvSpring.map("sessionId", sessionId)), "disconnect");
        checkEquals(disconnect.get("disconnected"), Boolean.TRUE, "disconnect closes the session");
        expectError(client.call("oumv/observe", OumvSpring.map("level", "L0", "sessionId", sessionId)), -32011,
                "a disconnected session is rejected");

        // a live session keeps working
        Map<String, Object> fresh = result(client.call("oumv/handshake",
                OumvSpring.map("protocolVersion", "1.6.0")), "handshake 1.6.0");
        String freshSession = String.valueOf(fresh.get("sessionId"));
        Map<String, Object> withSession = result(client.call("oumv/observe",
                OumvSpring.map("level", "L0", "sessionId", freshSession)), "observe with session");
        checkEquals(withSession.get("level"), "L0", "a live sessionId is accepted");
    }

    // ------------------------------------------------------------ helpers

    /**
     * §3: a cancel written while a build is still running must interrupt it. Both
     * lines are written before either answer is read; a stdio loop that dispatched
     * inline would only reach the cancel after the build finished.
     */
    static void runCancel(Client client) throws Exception {
        Map<String, Object> handshake = result(client.call("oumv/handshake", OumvSpring.map()),
                "cancel handshake");
        String sessionId = String.valueOf(handshake.get("sessionId"));
        String requestId = "selftest-cancel-op";

        long buildId = client.send("oumv/build", OumvSpring.map(
                "sessionId", sessionId, "requestId", requestId, "command", "sleep 2"));
        long cancelId = client.send("oumv/cancel", OumvSpring.map(
                "sessionId", sessionId, "requestId", requestId));

        Map<String, Object> build = null;
        Map<String, Object> cancel = null;
        for (int attempt = 0; attempt < 8 && (build == null || cancel == null); attempt++) {
            Map<String, Object> frame = client.readFrame();
            Object id = frame.get("id");
            if (id instanceof Number number && number.longValue() == buildId) {
                build = frame;
            } else if (id instanceof Number number && number.longValue() == cancelId) {
                cancel = frame;
            }
        }
        check(build != null, "the cancelled build answered");
        check(cancel != null, "the cancel answered while the build was running");
        if (cancel != null) {
            Map<?, ?> cancelledResult = (Map<?, ?>) cancel.get("result");
            check(cancelledResult != null, "cancel answered a result");
            if (cancelledResult != null) {
                checkEquals(cancelledResult.get("cancelled"), Boolean.TRUE,
                        "cancel answers cancelled=true for the in-flight build");
                checkEquals(cancelledResult.get("requestId"), requestId,
                        "cancel names the request it cancelled");
            }
        }
        if (build != null) {
            expectError(build, -32008, "the cancelled build is -32008");
            checkEquals(deep(build, "error", "data", "reason"), "cancelled",
                    "the cancelled build carries reason=cancelled");
        }

        // A cancel for a request that already finished still answers honestly.
        long lateId = client.send("oumv/cancel", OumvSpring.map(
                "sessionId", sessionId, "requestId", requestId));
        Map<String, Object> late = null;
        for (int attempt = 0; attempt < 4 && late == null; attempt++) {
            Map<String, Object> frame = client.readFrame();
            Object id = frame.get("id");
            if (id instanceof Number number && number.longValue() == lateId) {
                late = frame;
            }
        }
        check(late != null, "the late cancel answered");
        if (late != null) {
            Map<?, ?> lateResult = (Map<?, ?>) late.get("result");
            check(lateResult != null, "the late cancel answered a result");
            if (lateResult != null) {
                checkEquals(lateResult.get("cancelled"), Boolean.FALSE,
                        "a late cancel answers cancelled=false");
                checkEquals(lateResult.get("finished"), Boolean.TRUE,
                        "a late cancel answers finished=true");
            }
        }
    }

    static boolean hasRoute(List<?> routes, String method, String path, String handler) {
        for (Object raw : routes) {
            if (!(raw instanceof Map)) {
                continue;
            }
            Map<?, ?> route = (Map<?, ?>) raw;
            boolean matches = method.equals(route.get("method")) && path.equals(route.get("path"));
            if (handler != null) {
                matches = matches && handler.equals(route.get("handlerName"));
            }
            if (matches) {
                return true;
            }
        }
        return false;
    }

    static Map<String, Object> result(Map<String, Object> response, String label) {
        if (response.get("error") != null) {
            failures++;
            checks++;
            System.out.println("  ✗ " + label + " returned error " + OumvSpring.Json.stringify(response.get("error")));
            throw new IllegalStateException(label + " failed");
        }
        Object result = response.get("result");
        if (!(result instanceof Map)) {
            failures++;
            checks++;
            System.out.println("  ✗ " + label + " returned no object result");
            throw new IllegalStateException(label + " failed");
        }
        @SuppressWarnings("unchecked")
        Map<String, Object> map = (Map<String, Object>) result;
        return map;
    }

    static void expectError(Map<String, Object> response, int code, String label) {
        Map<String, Object> error = asObject(response.get("error"));
        boolean ok = error != null && ((Number) error.get("code")).intValue() == code;
        check(ok, label + (ok ? "" : " (got " + OumvSpring.Json.stringify(response) + ")"));
    }

    @SuppressWarnings("unchecked")
    static Map<String, Object> asObject(Object value) {
        return value instanceof Map ? (Map<String, Object>) value : null;
    }

    static Object deep(Object node, String... path) {
        Object current = node;
        for (String key : path) {
            if (!(current instanceof Map)) {
                return null;
            }
            current = ((Map<?, ?>) current).get(key);
        }
        return current;
    }

    static void check(boolean ok, String label) {
        checks++;
        if (ok) {
            System.out.println("  ✓ " + label);
        } else {
            failures++;
            System.out.println("  ✗ " + label);
        }
    }

    static void checkEquals(Object got, Object want, String label) {
        boolean ok = got == null ? want == null : got.equals(want);
        check(ok, label + (ok ? "" : " (got " + OumvSpring.Json.stringify(got) + ", want "
                + OumvSpring.Json.stringify(want) + ")"));
    }

    static String occ(String content) {
        try {
            MessageDigest digest = MessageDigest.getInstance("SHA-256");
            byte[] hash = digest.digest(content.getBytes(StandardCharsets.UTF_8));
            StringBuilder sb = new StringBuilder("sha256:");
            for (byte b : hash) {
                sb.append(Character.forDigit((b >> 4) & 0xF, 16));
                sb.append(Character.forDigit(b & 0xF, 16));
            }
            return sb.toString();
        } catch (Exception err) {
            throw new IllegalStateException(err);
        }
    }

    static String quote(String value) {
        return "'" + value.replace("'", "'\\''") + "'";
    }

    /** Newline-delimited JSON-RPC client over the adapter's stdio transport. */
    static final class Client implements Closeable {
        final Process process;
        final BufferedWriter writer;
        final BufferedReader reader;
        long nextId = 1;
        String sessionId;

        Client(String... command) throws IOException {
            // The adapter runs as a child JVM: give it the same classpath this test
            // runs with, so an optional JDBC driver (§14.2 block) is visible to it.
            String inherited = System.getProperty("java.class.path");
            List<String> argv = new java.util.ArrayList<>();
            argv.add(command[0]);
            if (inherited != null && !inherited.isBlank()) {
                argv.add("-cp");
                argv.add(inherited);
            }
            for (int index = 1; index < command.length; index++) {
                argv.add(command[index]);
            }
            ProcessBuilder builder = new ProcessBuilder(argv);
            builder.redirectError(ProcessBuilder.Redirect.INHERIT);
            this.process = builder.start();
            this.writer = new BufferedWriter(
                    new OutputStreamWriter(process.getOutputStream(), StandardCharsets.UTF_8));
            this.reader = new BufferedReader(
                    new InputStreamReader(process.getInputStream(), StandardCharsets.UTF_8));
        }

        Map<String, Object> call(String method, Map<String, Object> params) throws IOException {
            // Wire 1.11.0: a metered runtime requires the handshake session on every call.
            Map<String, Object> effective = new java.util.LinkedHashMap<>(
                    params == null ? java.util.Map.of() : params);
            if (!method.equals("oumv/handshake") && !method.equals("oumv/disconnect")
                    && !effective.containsKey("sessionId")) {
                String issued = ensureSession();
                if (issued != null && !issued.isEmpty()) {
                    effective.put("sessionId", issued);
                }
            }
            return rawCall(method, effective);
        }

        String ensureSession() throws IOException {
            if (sessionId != null) {
                return sessionId;
            }
            Map<String, Object> handshake = rawCall("oumv/handshake", OumvSpring.map());
            Object result = handshake.get("result");
            if (result instanceof Map<?, ?> map && map.get("sessionId") instanceof String issued) {
                sessionId = issued;
            }
            return sessionId;
        }

        /** Sends a frame exactly as asked — used by the session/refusal checks. */
        Map<String, Object> rawCall(String method, Map<String, Object> params) throws IOException {
            Map<String, Object> request = OumvSpring.map(
                    "jsonrpc", "2.0", "id", nextId++, "method", method, "params", params);
            writer.write(OumvSpring.Json.stringify(request));
            writer.newLine();
            writer.flush();
            String line = reader.readLine();
            if (line == null) {
                throw new IOException("adapter closed stdout before answering " + method);
            }
            try {
                return asObject(OumvSpring.Json.parse(line));
            } catch (OumvSpring.Json.ParseException err) {
                throw new IOException("adapter returned non-JSON: " + line, err);
            }
        }

        /** Writes a frame without waiting: the reply is read with {@link #readFrame()}. */
        long send(String method, Map<String, Object> params) throws IOException {
            long id = nextId++;
            Map<String, Object> request = OumvSpring.map(
                    "jsonrpc", "2.0", "id", id, "method", method, "params", params);
            writer.write(OumvSpring.Json.stringify(request));
            writer.newLine();
            writer.flush();
            return id;
        }

        Map<String, Object> readFrame() throws IOException {
            String line = reader.readLine();
            if (line == null) {
                throw new IOException("adapter closed stdout before answering");
            }
            try {
                return asObject(OumvSpring.Json.parse(line));
            } catch (OumvSpring.Json.ParseException err) {
                throw new IOException("adapter returned non-JSON: " + line, err);
            }
        }

        @Override
        public void close() throws IOException {
            try {
                writer.close();
            } catch (IOException ignored) {
                // the process may have exited already
            }
            process.destroy();
            try {
                process.waitFor();
            } catch (InterruptedException err) {
                Thread.currentThread().interrupt();
            }
        }
    }

    static void runV2JavaHelpers(Path adapter, Path root) throws Exception {
        System.out.println();
        System.out.println("---- v2 Java helpers (OumvOutboundGuard, OumvEphemeralDb, --sandbox-ephemeral)");
        // 1. OumvOutboundGuard fail_closed and record_stub
        OumvOutboundGuard.enter("fail_closed", java.util.Set.of("internal.svc"), "jsess-1", "00-aa-bb-01");
        boolean blocked = false;
        try {
            OumvOutboundGuard.checkHttp("POST", "https://payments.example.com/charge");
        } catch (OumvOutboundGuard.SideEffectBlockedException expected) {
            blocked = true;
        }
        check(blocked, "OumvOutboundGuard blocks external HTTP in fail_closed");
        check(OumvOutboundGuard.checkHttp("GET", "http://internal.svc/ping"),
                "OumvOutboundGuard allows allowlisted host");
        List<OumvOutboundGuard.SideEffectRecord> recs = OumvOutboundGuard.exitAndCollect();
        check(recs.size() == 2 && "blocked".equals(recs.get(0).action) && "allowed".equals(recs.get(1).action),
                "OumvOutboundGuard records blocked and allowed actions");

        OumvOutboundGuard.enter("record_stub", java.util.Set.of(), "jsess-2", "");
        check(!OumvOutboundGuard.checkHttp("POST", "https://mail.example.com/send"),
                "OumvOutboundGuard stubs external HTTP in record_stub");
        OumvOutboundGuard.checkBroker("kafka", "order.created");
        List<OumvOutboundGuard.SideEffectRecord> stubRecs = OumvOutboundGuard.exitAndCollect();
        check(stubRecs.size() == 2 && "stubbed".equals(stubRecs.get(1).action),
                "OumvOutboundGuard records stubbed broker publish");

        // 2. OumvEphemeralDb SQLite clone + cleanup
        Path srcDb = Files.createTempFile("oumv-src-", ".db");
        Files.writeString(srcDb, "sqlite-fixture");
        Path clonedPath;
        try (OumvEphemeralDb.EphemeralHandle h = OumvEphemeralDb.create("jdbc:sqlite:" + srcDb)) {
            check("sqlite".equals(h.driver) && h.jdbcUrl.startsWith("jdbc:sqlite:"),
                    "OumvEphemeralDb creates isolated sqlite clone");
            clonedPath = Paths.get(h.jdbcUrl.substring("jdbc:sqlite:".length()));
            check(Files.exists(clonedPath) && !clonedPath.equals(srcDb),
                    "OumvEphemeralDb clone exists separately from source");
        }
        check(!Files.exists(clonedPath), "OumvEphemeralDb deletes clone on close");
        Files.deleteIfExists(srcDb);

        // 3. --sandbox-ephemeral handshake capability
        try (Client eph = new Client("java", adapter.toString(), "--root", root.toString(), "--stdio", "--sandbox-ephemeral")) {
            Map<String, Object> hs = result(eph.call("oumv/handshake", OumvSpring.map("protocolVersion", "1.10.0")), "eph handshake");
            checkEquals(deep(hs, "capabilities", "verify", "sandboxEphemeral"), Boolean.TRUE,
                    "with --sandbox-ephemeral handshake advertises verify.sandboxEphemeral");
        }
    }
}

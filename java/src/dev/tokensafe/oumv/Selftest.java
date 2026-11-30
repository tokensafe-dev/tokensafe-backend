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
                OumvSpring.map("protocolVersion", "1.8.0")), "handshake");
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
    }

    static void runQueryPolicy(Client client) throws Exception {
        System.out.println();
        System.out.println("---- §14.2 workspace policy (--no-query)");
        Map<String, Object> handshake = result(client.call("oumv/handshake",
                OumvSpring.map("protocolVersion", "1.8.0")), "policy handshake");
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
                "--verify-cmd", "javac -d " + quote(classes.toString()) + " {file}")) {
            run(client, root);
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

        System.out.println();
        System.out.println(failures == 0
                ? "selftest PASSED (" + checks + " checks)"
                : "selftest FAILED (" + failures + " of " + checks + " checks failed)");
        System.exit(failures == 0 ? 0 : 1);
    }

    static void run(Client client, Path root) throws Exception {
        // ---- handshake -------------------------------------------------
        Map<String, Object> handshake = client.call("oumv/handshake", OumvSpring.map("protocolVersion", "1.0.0"));
        Map<String, Object> handshakeResult = result(handshake, "handshake");
        check("1.8.0".equals(handshakeResult.get("protocolVersion")), "handshake serves protocol 1.8.0");
        check("backend".equals(handshakeResult.get("profile")), "handshake profile is backend");
        check(handshakeResult.get("sessionId") instanceof String, "handshake issues a sessionId");
        String sessionId = String.valueOf(handshakeResult.get("sessionId"));
        checkEquals(deep(handshakeResult, "capabilities", "observe", "levels"), List.of("L0", "L1", "L2", "L3"),
                "without --app-url the handshake advertises L0-L3 (no L4)");
        checkEquals(deep(handshakeResult, "capabilities", "understand", "causality"), Boolean.FALSE,
                "without --app-url the handshake does not claim causality");
        checkEquals(deep(handshakeResult, "capabilities", "mutate", "inlineVerify"), Boolean.TRUE,
                "the handshake advertises mutate.inlineVerify (wire 1.7.0)");
        checkEquals(deep(handshakeResult, "capabilities", "verify", "sandboxRollback"), null,
                "the sidecar does not advertise verify.sandboxRollback");

        // ---- observe L0/L1 ---------------------------------------------
        Map<String, Object> l0 = result(client.call("oumv/observe", OumvSpring.map("level", "L0")), "observe L0");
        check("L0".equals(l0.get("level")), "observe L0 level echo");
        check("json".equals(l0.get("format")), "observe L0 format is json");
        checkEquals(deep(l0, "data", "framework"), "spring", "observe L0 framework=spring");
        int activeRoutes = ((Number) deep(l0, "data", "activeRoutes")).intValue();
        checkEquals(activeRoutes, 17, "observe L0 activeRoutes is the scanned route count (17)");

        Map<String, Object> l1 = result(client.call("oumv/observe", OumvSpring.map("level", "L1")), "observe L1");
        Object routes = deep(l1, "data", "routes");
        check(routes instanceof List && ((List<?>) routes).size() == 17, "observe L1 returns 17 routes");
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

        Map<String, Object> sandboxRefused = client.call("oumv/verify",
                OumvSpring.map("target", "GET /api/products", "sandbox", OumvSpring.map("mode", "rollback")));
        expectError(sandboxRefused, -32006, "an unadvertised sandbox is refused with -32006");
        Map<String, Object> sandboxError = asObject(sandboxRefused.get("error"));
        checkEquals(deep(sandboxError, "data", "reason"), "capability_not_advertised",
                "the sandbox refusal carries data.reason=capability_not_advertised");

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

        // ---- §3.2 per-session budget (wire 1.8.0) ----------------------
        Map<String, Object> limited = result(client.call("oumv/handshake",
                OumvSpring.map("protocolVersion", "1.8.0", "rateLimitRequests", 3)), "handshake limited");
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
}

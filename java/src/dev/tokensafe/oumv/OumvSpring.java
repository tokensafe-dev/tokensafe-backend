package dev.tokensafe.oumv;

/*
 * OumvSpring — a JDK-only OUMV backend adapter for Spring Boot workspaces.
 *
 * Design constraints (deliberate, not incidental):
 *   - ONE file, no Maven/Gradle dependency, no Spring jar on the classpath. It is
 *     launched with the JDK single-file source launcher:
 *         java OumvSpring.java --root <project> --stdio
 *         java OumvSpring.java --root <project> --port 7331
 *   - The routing surface is derived STATICALLY from Spring annotations
 *     (@RestController/@Controller, @RequestMapping, @GetMapping, ...). There is
 *     no live Spring ApplicationContext: this sidecar never boots the application.
 *   - With `--app-url <base>` the sidecar also dispatches `verify` against the
 *     running application and records the real request as an L4 trace; without it
 *     no request flows through this process, so L4 stays `-32006` and causality
 *     returns observed=false with an explicit note. Nothing is ever fabricated.
 *   - verify runs the real configured command (default `javac {file}`) and reports
 *     its real exit status; it never claims an HTTP dispatch it did not perform.
 *
 * Wire contract: OUMV wire 1.11.0, backend profile, including the §4.1 result
 * versioning, §3 correlation/cancel, the §4.3 batch/preview/index/build
 * extensions, the §4.3 `applyEdit.verify` inline verification and the actionable
 * `-32009` patch-hunk hints (occurrences/nearest + suggestedWindow), and — when
 * `--app-url` points at the running application — L4 request traces from real
 * `verify` dispatches (§4.1, §4.5).
 */

import com.sun.net.httpserver.Headers;
import com.sun.net.httpserver.HttpExchange;
import com.sun.net.httpserver.HttpServer;

import java.io.BufferedOutputStream;
import java.io.BufferedReader;
import java.io.ByteArrayOutputStream;
import java.io.FileDescriptor;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.io.PrintStream;
import java.net.InetSocketAddress;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.sql.Connection;
import java.sql.DriverManager;
import java.sql.PreparedStatement;
import java.sql.ResultSet;
import java.sql.ResultSetMetaData;
import java.sql.SQLException;
import java.nio.file.FileVisitResult;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.nio.file.SimpleFileVisitor;
import java.nio.file.StandardCopyOption;
import java.nio.file.attribute.BasicFileAttributes;
import java.nio.file.attribute.PosixFilePermissions;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.time.Instant;
import java.time.ZoneOffset;
import java.time.format.DateTimeFormatter;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.Comparator;
import java.util.Deque;
import java.util.HashSet;
import java.util.Iterator;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Properties;
import java.util.Set;
import java.util.TreeSet;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicReference;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

public final class OumvSpring {

    static final String NAME = "oumv-java-spring";
    static final String VERSION = "0.4.0";
    static final String PROTOCOL_VERSION = "1.11.0";
    static final int SUPPORTED_MAJOR = 1;
    static final int SUPPORTED_MINOR_MAX = 11;
    static final String PROFILE = "backend";
    static final String FRAMEWORK = "spring";
    static final String[] OBSERVE_LEVELS = { "L0", "L1", "L2", "L3" };
    static final String[] OBSERVE_LEVELS_WITH_TRACES = { "L0", "L1", "L2", "L3", "L4" };
    static final int MAX_REQUEST_TRACES = 128;
    static final int DEFAULT_SESSION_TTL_SECONDS = 3600;
    static final int MAX_BATCH_ITEMS = 16;
    static final int MAX_BODY_BYTES = 8 * 1024 * 1024;

    // ------------------------------------------------------------------ main

    public static void main(String[] args) {
        Options options;
        try {
            options = Options.parse(args);
        } catch (IllegalArgumentException err) {
            System.err.println("oumv-java-spring: " + err.getMessage());
            System.err.println(Options.USAGE);
            System.exit(2);
            return;
        }
        if (options.help) {
            System.out.println(Options.USAGE);
            return;
        }
        if (options.version) {
            System.out.println(NAME + " " + VERSION + " (OUMV " + PROTOCOL_VERSION + ")");
            return;
        }
        if (!Options.deploymentEnabled(options)) {
            System.err.println(
                    "oumv-java-spring: refusing to start in a production/staging environment without "
                            + "TOKENSAFE_OUMV_AUTH_TOKEN (set the token, or APP_ENV=development for a local run)");
            System.exit(2);
            return;
        }

        Engine engine;
        try {
            engine = new Engine(options);
        } catch (IOException err) {
            System.err.println("oumv-java-spring: cannot open workspace root: " + err.getMessage());
            System.exit(2);
            return;
        }

        if (options.scan) {
            try {
                Object dump = engine.scanDump();
                System.out.println(Json.stringify(dump));
            } catch (RuntimeException err) {
                System.err.println("oumv-java-spring: scan failed: " + err);
                System.exit(1);
            }
            return;
        }

        if (options.stdio) {
            engine.runStdio();
        } else {
            try {
                engine.runHttp();
            } catch (IOException err) {
                System.err.println("oumv-java-spring: cannot start HTTP server: " + err.getMessage());
                System.exit(2);
            }
        }
    }

    // ------------------------------------------------------------ cross-site

    /**
     * Browser cross-site policy for every HTTP endpoint (the shared OUMV contract):
     * <ul>
     *   <li>an {@code Origin}, when present, must be loopback ({@code localhost},
     *       {@code *.localhost}, {@code 127.0.0.0/8}, {@code [::1]}; http/https, any port)
     *       or exactly match the allowlist; the literal {@code null} is refused;</li>
     *   <li>without a token the {@code Host} name must be loopback or allowlisted, so a
     *       DNS-rebound name cannot reach the tokenless sidecar;</li>
     *   <li>CORS reflects the accepted origin only, never {@code *}.</li>
     * </ul>
     */
    static final class CrossSiteGuard {
        private static final Pattern IPV4 = Pattern.compile("(\\d{1,3})\\.(\\d{1,3})\\.(\\d{1,3})\\.(\\d{1,3})");

        final List<String> allowedOrigins;
        final List<String> allowedHosts;

        CrossSiteGuard(List<String> allowedOrigins, List<String> allowedHosts) {
            this.allowedOrigins = allowedOrigins;
            this.allowedHosts = allowedHosts;
        }

        static List<String> splitList(String raw) {
            List<String> out = new ArrayList<>();
            if (raw == null) {
                return out;
            }
            for (String part : raw.split(",")) {
                String trimmed = part.trim();
                while (trimmed.endsWith("/")) {
                    trimmed = trimmed.substring(0, trimmed.length() - 1);
                }
                if (!trimmed.isEmpty()) {
                    out.add(trimmed);
                }
            }
            return out;
        }

        /** Null when the request may proceed, otherwise the refusal reason. */
        String refusal(String origin, String hostHeader, boolean tokenConfigured) {
            return refusal(origin, hostHeader, tokenConfigured, null);
        }

        /** Null when the request may proceed, otherwise the refusal reason. */
        String refusal(String origin, String hostHeader, boolean tokenConfigured, String secFetchSite) {
            if (!tokenConfigured
                    && (hostHeader == null || hostHeader.trim().isEmpty() || !hostAllowed(hostHeader.trim()))) {
                return "host_not_allowed";
            }
            String fetchSite = secFetchSite == null ? "" : secFetchSite.trim().toLowerCase(Locale.ROOT);
            if (origin != null) {
                String trimmed = origin.trim();
                if (!originAllowed(trimmed)) {
                    return "origin_not_allowed";
                }
                if ("cross-site".equals(fetchSite) && !originExplicitlyListed(trimmed)) {
                    return "origin_not_allowed";
                }
            } else if ("cross-site".equals(fetchSite) && !tokenConfigured) {
                return "origin_not_allowed";
            }
            return null;
        }

        private boolean originExplicitlyListed(String origin) {
            String normalized = origin.trim();
            while (normalized.endsWith("/")) {
                normalized = normalized.substring(0, normalized.length() - 1);
            }
            for (String entry : allowedOrigins) {
                if ("*".equals(entry)) {
                    continue;
                }
                if (entry.equalsIgnoreCase(normalized)) {
                    return true;
                }
            }
            return false;
        }

        boolean originAllowed(String origin) {
            if (origin.isEmpty() || "null".equalsIgnoreCase(origin) || "*".equals(origin)) {
                return false;
            }
            if (originExplicitlyListed(origin)) {
                return true;
            }
            URI uri;
            try {
                uri = new URI(origin);
            } catch (java.net.URISyntaxException err) {
                return false;
            }
            String scheme = uri.getScheme();
            if (scheme == null || !(scheme.equalsIgnoreCase("http") || scheme.equalsIgnoreCase("https"))) {
                return false;
            }
            String path = uri.getRawPath();
            if (uri.getRawUserInfo() != null || uri.getRawQuery() != null || uri.getRawFragment() != null
                    || (path != null && !path.isEmpty())) {
                return false;
            }
            return isLoopbackName(uri.getHost());
        }

        boolean hostAllowed(String hostHeader) {
            String name = hostName(hostHeader);
            if (isLoopbackName(name)) {
                return true;
            }
            for (String allowed : allowedHosts) {
                if (allowed.equalsIgnoreCase(hostHeader) || allowed.equalsIgnoreCase(name)) {
                    return true;
                }
            }
            return false;
        }

        /** The name part of a Host header: {@code [::1]:8080 -> ::1}, {@code a.test:80 -> a.test}. */
        static String hostName(String hostHeader) {
            String h = hostHeader.trim();
            if (h.startsWith("[")) {
                int close = h.indexOf(']');
                return close < 0 ? h : h.substring(1, close);
            }
            int colon = h.indexOf(':');
            if (colon >= 0 && colon == h.lastIndexOf(':')) {
                return h.substring(0, colon);
            }
            return h;
        }

        static boolean isLoopbackName(String host) {
            if (host == null) {
                return false;
            }
            String h = host.trim().toLowerCase(Locale.ROOT);
            if (h.startsWith("[") && h.endsWith("]")) {
                h = h.substring(1, h.length() - 1);
            }
            if (h.equals("localhost") || h.endsWith(".localhost")) {
                return true;
            }
            if (h.equals("::1") || h.equals("0:0:0:0:0:0:0:1")) {
                return true;
            }
            Matcher m = IPV4.matcher(h);
            if (!m.matches()) {
                return false;
            }
            for (int g = 1; g <= 4; g++) {
                if (Integer.parseInt(m.group(g)) > 255) {
                    return false;
                }
            }
            return Integer.parseInt(m.group(1)) == 127;
        }
    }

    // --------------------------------------------------------------- options

    static final class Options {
        Path root = Paths.get(".");
        boolean stdio;
        boolean scan;
        boolean help;
        boolean version;
        boolean descriptor = true;
        boolean readOnly;
    /**
     * The host application actually mounts OumvSandboxFilter. Only then may the
     * handshake advertise verify.sandboxRollback: the capability is a promise
     * that a dry-run probe is rolled back by the application, and the sidecar
     * cannot observe a servlet filter from another process.
     */
    boolean sandboxRollback;
        boolean sandboxEphemeral;
        String host = "127.0.0.1";
        int port = 7331;
        String token;
        /**
         * Extra browser origins accepted besides loopback (exact match, comma-separated);
         * {@code --allowed-origins}, falling back to {@code OUMV_ALLOWED_ORIGINS}.
         */
        String allowedOrigins;
        /**
         * Extra Host names a tokenless sidecar answers besides loopback (DNS rebinding
         * guard); {@code --allowed-hosts}, falling back to {@code OUMV_ALLOWED_HOSTS}.
         */
        String allowedHosts;
        String verifyCmd = "javac {file}";
        String verifyFile;
        long verifyTimeoutMs = 120_000L;
        /**
         * §14.3 commands a client may request through {@code params.command}
         * (comma-separated; {@code TOKENSAFE_OUMV_BUILD_ALLOWLIST} when the flag is
         * absent). The configured verify command always runs; a client-named command
         * must be listed here, in the env, or in .tokensafe/oumv.json build.allowlist.
         */
        String buildAllowlist;
        /**
         * Base URL of the running application (e.g. {@code http://127.0.0.1:8080}).
         * With it, {@code verify} dispatches endpoint targets over HTTP and every
         * real response becomes an L4 trace; without it the sidecar runs only the
         * static verification command and answers L4 with -32006.
         */
        String appUrl;
        /**
         * JDBC URL of a database this sidecar may read (§14.2 {@code oumv/query}).
         * The driver must be on the classpath; the connection is opened read-only and
         * the statement allow-list is enforced before it is even opened.
         */
        String dbUrl;
        String dbUser;
        /** Name of the environment variable holding the password — never a literal. */
        String dbPasswordEnv;
        /** Workspace policy: keep the capability advertised but refuse every query. */
        boolean queryDisabled;

        static final String USAGE = String.join("\n",
                "oumv-java-spring — JDK-only OUMV backend adapter for Spring Boot workspaces",
                "",
                "Usage:",
                "  java OumvSpring.java --root <project> [--stdio | --port <n>] [options]",
                "",
                "Options:",
                "  --root <dir>              workspace root scanned for .java sources (default: .)",
                "  --stdio                   newline-delimited JSON-RPC on stdin/stdout (spec §2.5)",
                "  --port <n>                HTTP port for /__oumv/rpc (default 7331; 0 = ephemeral)",
                "  --host <addr>             HTTP bind address (default 127.0.0.1)",
                "  --token <token>           require X-OUMV-Session-Token / Bearer on HTTP",
                "                            (env TOKENSAFE_OUMV_AUTH_TOKEN, then OUMV_TOKEN)",
                "  --allowed-origins <list>  comma-separated browser origins accepted besides",
                "                            loopback (env OUMV_ALLOWED_ORIGINS)",
                "  --allowed-hosts <list>    comma-separated Host names a tokenless sidecar",
                "                            answers besides loopback (env OUMV_ALLOWED_HOSTS)",
                "  --verify-cmd <cmd>        verification command, {file} placeholder",
                "                            (default: javac {file})",
                "  --verify-file <path>      file the verification command compiles",
                "                            (default: resolved from the verify target)",
                "  --verify-timeout-ms <n>   verification timeout (default 120000)",
                "  --app-url <base>          running application base URL (e.g. http://127.0.0.1:8080):",
                "  --sandbox-rollback        the application mounts OumvSandboxFilter; advertise verify.sandboxRollback",
                "                            verify dispatches endpoint targets over HTTP and records",
                "                            each real response as an L4 trace",
                "  --db <jdbc-url>           read-only database for oumv/query (§14.2); the driver",
                "                            must be on the classpath (e.g. --class-path h2.jar)",
                "  --db-user <user>          database user for --db",
                "  --db-password-env <NAME>  environment variable holding the database password",
                "  --no-query                workspace policy permissions.query=false: the capability",
                "                            stays advertised and oumv/query answers -32007",
                "  --no-descriptor           do not write ~/.tokensafe/runtimes/<hash>.json",
                "  --read-only               do not register applyEdit/verify (spec §8.5)",
                "  --scan                    print the statically scanned route table and exit",
                "  --version                 print the adapter version",
                "  --help                    print this help",
                "",
                "Conformance: Level 3 with --app-url (L0-L4 observe, runtime causality from real",
                "dispatches, batch/preview/index/build, sessions, OCC edits). Without --app-url",
                "the sidecar runs no application request, answers L4 with -32006 and does not",
                "advertise L4 or causality — it never fabricates a trace.");

        static Options parse(String[] args) {
            Options o = new Options();
            for (int i = 0; i < args.length; i++) {
                String arg = args[i];
                switch (arg) {
                    case "--root":
                        o.root = Paths.get(requireValue(args, ++i, arg));
                        break;
                    case "--stdio":
                        o.stdio = true;
                        break;
                    case "--scan":
                        o.scan = true;
                        break;
                    case "--port":
                        o.port = Integer.parseInt(requireValue(args, ++i, arg));
                        break;
                    case "--host":
                        o.host = requireValue(args, ++i, arg);
                        break;
                    case "--token":
                        o.token = requireValue(args, ++i, arg);
                        break;
                    case "--allowed-origins":
                        o.allowedOrigins = requireValue(args, ++i, arg);
                        break;
                    case "--allowed-hosts":
                        o.allowedHosts = requireValue(args, ++i, arg);
                        break;
                    case "--verify-cmd":
                        o.verifyCmd = requireValue(args, ++i, arg);
                        break;
                    case "--verify-file":
                        o.verifyFile = requireValue(args, ++i, arg);
                        break;
                    case "--verify-timeout-ms":
                        o.verifyTimeoutMs = Long.parseLong(requireValue(args, ++i, arg));
                        break;
                    case "--app-url": {
                        String raw = requireValue(args, ++i, arg).trim();
                        while (raw.endsWith("/")) {
                            raw = raw.substring(0, raw.length() - 1);
                        }
                        o.appUrl = raw;
                        break;
                    }
                    case "--no-descriptor":
                        o.descriptor = false;
                        break;
                    case "--db":
                        o.dbUrl = requireValue(args, ++i, arg).trim();
                        break;
                    case "--db-user":
                        o.dbUser = requireValue(args, ++i, arg);
                        break;
                    case "--db-password-env":
                        o.dbPasswordEnv = requireValue(args, ++i, arg);
                        break;
                    case "--no-query":
                        o.queryDisabled = true;
                        break;
                    case "--read-only":
                        o.readOnly = true;
                        break;
                    case "--sandbox-rollback":
                        o.sandboxRollback = true;
                        break;
                    case "--sandbox-ephemeral":
                        o.sandboxEphemeral = true;
                        break;
                    case "--version":
                        o.version = true;
                        break;
                    case "--help":
                    case "-h":
                        o.help = true;
                        break;
                    default:
                        throw new IllegalArgumentException("unknown argument " + arg);
                }
            }
            // An explicit flag wins over the environment (same names as every adapter).
            if (o.allowedOrigins == null) {
                o.allowedOrigins = System.getenv("OUMV_ALLOWED_ORIGINS");
            }
            if (o.allowedHosts == null) {
                o.allowedHosts = System.getenv("OUMV_ALLOWED_HOSTS");
            }
            // A launcher hands the session token over in the environment so it never
            // shows on a command line (ps); --token still wins.
            if (o.token == null) {
                o.token = envToken(System.getenv());
            }
            if (o.buildAllowlist == null) {
                o.buildAllowlist = System.getenv("TOKENSAFE_OUMV_BUILD_ALLOWLIST");
            }
            if (!o.sandboxRollback) {
                String raw = System.getenv("TOKENSAFE_OUMV_SANDBOX_ROLLBACK");
                o.sandboxRollback = raw != null
                        && ("1".equals(raw.trim()) || "true".equalsIgnoreCase(raw.trim()));
            }
            return o;
        }

        /** Session-token variables read, in order, when {@code --token} is absent. */
        static final List<String> TOKEN_ENV = List.of("TOKENSAFE_OUMV_AUTH_TOKEN", "OUMV_TOKEN");

        /**
         * P0-5: an unset tier is production-like (fail-closed), exactly like Go's
         * DetectEnvironment. A sidecar starts without a token only for an explicit
         * development tier or the launcher marker (TOKENSAFE_OUMV_AUTOMOUNT=1);
         * an explicit production/staging value always wins over the marker, and
         * {@code TOKENSAFE_OUMV_ENABLED=false} disables every tier.
         */
        static boolean deploymentEnabled(Options options) {
            String flag = System.getenv("TOKENSAFE_OUMV_ENABLED");
            if (flag != null) {
                String value = flag.trim().toLowerCase(Locale.ROOT);
                if (value.equals("0") || value.equals("false") || value.equals("no") || value.equals("off")) {
                    return false;
                }
            }
            boolean productionLike = false;
            boolean developmentTier = false;
            boolean tierSet = false;
            for (String name : List.of("APP_ENV", "ENVIRONMENT", "SPRING_PROFILES_ACTIVE")) {
                String value = System.getenv(name);
                if (value == null) {
                    continue;
                }
                for (String part : value.split(",")) {
                    String tier = part.trim().toLowerCase(Locale.ROOT);
                    if (tier.isEmpty()) {
                        continue;
                    }
                    tierSet = true;
                    if (tier.equals("production") || tier.equals("prod")
                            || tier.equals("staging") || tier.equals("stage")) {
                        productionLike = true;
                    }
                    if (tier.equals("development") || tier.equals("dev") || tier.equals("test")
                            || tier.equals("local") || tier.equals("localhost")) {
                        developmentTier = true;
                    }
                }
            }
            if (!tierSet) {
                // Same marker as `tokensafe run-backend`: names a tier only when
                // no tier variable is set, and never overrides production.
                String marker = System.getenv("TOKENSAFE_OUMV_AUTOMOUNT");
                String value = marker == null ? "" : marker.trim().toLowerCase(Locale.ROOT);
                developmentTier = value.equals("1") || value.equals("true")
                        || value.equals("yes") || value.equals("on");
            }
            if (productionLike) {
                developmentTier = false;
            }
            boolean tokenConfigured = options.token != null && !options.token.trim().isEmpty();
            return developmentTier || tokenConfigured;
        }

        static String envToken(Map<String, String> env) {
            for (String name : TOKEN_ENV) {
                String value = env.get(name);
                if (value != null && !value.trim().isEmpty()) {
                    return value.trim();
                }
            }
            return null;
        }

        static String requireValue(String[] args, int index, String flag) {
            if (index >= args.length) {
                throw new IllegalArgumentException("missing value for " + flag);
            }
            return args[index];
        }
    }

    // ------------------------------------------------------------ JSON codec

    static final class Json {
        static final class ParseException extends Exception {
            ParseException(String message) {
                super(message);
            }
        }

        static Object parse(String text) throws ParseException {
            Parser parser = new Parser(text);
            Object value = parser.readValue();
            parser.skipWs();
            if (!parser.done()) {
                throw new ParseException("trailing content at offset " + parser.pos);
            }
            return value;
        }

        static String stringify(Object value) {
            StringBuilder out = new StringBuilder();
            write(value, out);
            return out.toString();
        }

        @SuppressWarnings("unchecked")
        static void write(Object value, StringBuilder out) {
            if (value == null) {
                out.append("null");
            } else if (value instanceof String) {
                out.append(quote((String) value));
            } else if (value instanceof Boolean) {
                out.append(value.toString());
            } else if (value instanceof Number) {
                Number number = (Number) value;
                if (number instanceof Double || number instanceof Float) {
                    double d = number.doubleValue();
                    if (Double.isNaN(d) || Double.isInfinite(d)) {
                        out.append('0');
                    } else if (d == Math.rint(d) && Math.abs(d) < 1e15) {
                        out.append(Long.toString((long) d));
                    } else {
                        out.append(Double.toString(d));
                    }
                } else {
                    out.append(number.toString());
                }
            } else if (value instanceof Map) {
                out.append('{');
                boolean first = true;
                for (Map.Entry<?, ?> entry : ((Map<?, ?>) value).entrySet()) {
                    if (!first) {
                        out.append(',');
                    }
                    first = false;
                    out.append(quote(String.valueOf(entry.getKey())));
                    out.append(':');
                    write(entry.getValue(), out);
                }
                out.append('}');
            } else if (value instanceof Iterable) {
                out.append('[');
                boolean first = true;
                for (Object item : (Iterable<Object>) value) {
                    if (!first) {
                        out.append(',');
                    }
                    first = false;
                    write(item, out);
                }
                out.append(']');
            } else {
                out.append(quote(String.valueOf(value)));
            }
        }

        static String quote(String raw) {
            StringBuilder sb = new StringBuilder(raw.length() + 2);
            sb.append('"');
            for (int i = 0; i < raw.length(); i++) {
                char c = raw.charAt(i);
                switch (c) {
                    case '"':
                        sb.append("\\\"");
                        break;
                    case '\\':
                        sb.append("\\\\");
                        break;
                    case '\n':
                        sb.append("\\n");
                        break;
                    case '\r':
                        sb.append("\\r");
                        break;
                    case '\t':
                        sb.append("\\t");
                        break;
                    case '\b':
                        sb.append("\\b");
                        break;
                    case '\f':
                        sb.append("\\f");
                        break;
                    default:
                        if (c < 0x20) {
                            sb.append(String.format("\\u%04x", (int) c));
                        } else {
                            sb.append(c);
                        }
                }
            }
            sb.append('"');
            return sb.toString();
        }

        static final class Parser {
            final String text;
            int pos;

            Parser(String text) {
                this.text = text;
            }

            boolean done() {
                return pos >= text.length();
            }

            void skipWs() {
                while (pos < text.length()) {
                    char c = text.charAt(pos);
                    if (c == ' ' || c == '\t' || c == '\n' || c == '\r') {
                        pos++;
                    } else {
                        return;
                    }
                }
            }

            char peek() throws ParseException {
                if (done()) {
                    throw new ParseException("unexpected end of JSON");
                }
                return text.charAt(pos);
            }

            void expect(char wanted) throws ParseException {
                skipWs();
                if (done() || text.charAt(pos) != wanted) {
                    throw new ParseException("expected '" + wanted + "' at offset " + pos);
                }
                pos++;
            }

            Object readValue() throws ParseException {
                skipWs();
                char c = peek();
                switch (c) {
                    case '{':
                        return readObject();
                    case '[':
                        return readArray();
                    case '"':
                        return readString();
                    case 't':
                        readLiteral("true");
                        return Boolean.TRUE;
                    case 'f':
                        readLiteral("false");
                        return Boolean.FALSE;
                    case 'n':
                        readLiteral("null");
                        return null;
                    default:
                        return readNumber();
                }
            }

            Map<String, Object> readObject() throws ParseException {
                Map<String, Object> map = new LinkedHashMap<>();
                expect('{');
                skipWs();
                if (!done() && text.charAt(pos) == '}') {
                    pos++;
                    return map;
                }
                while (true) {
                    skipWs();
                    String key = readString();
                    expect(':');
                    map.put(key, readValue());
                    skipWs();
                    char c = peek();
                    if (c == ',') {
                        pos++;
                        continue;
                    }
                    if (c == '}') {
                        pos++;
                        return map;
                    }
                    throw new ParseException("expected ',' or '}' at offset " + pos);
                }
            }

            List<Object> readArray() throws ParseException {
                List<Object> list = new ArrayList<>();
                expect('[');
                skipWs();
                if (!done() && text.charAt(pos) == ']') {
                    pos++;
                    return list;
                }
                while (true) {
                    list.add(readValue());
                    skipWs();
                    char c = peek();
                    if (c == ',') {
                        pos++;
                        continue;
                    }
                    if (c == ']') {
                        pos++;
                        return list;
                    }
                    throw new ParseException("expected ',' or ']' at offset " + pos);
                }
            }

            String readString() throws ParseException {
                skipWs();
                if (done() || text.charAt(pos) != '"') {
                    throw new ParseException("expected string at offset " + pos);
                }
                pos++;
                StringBuilder sb = new StringBuilder();
                while (true) {
                    if (done()) {
                        throw new ParseException("unterminated string");
                    }
                    char c = text.charAt(pos++);
                    if (c == '"') {
                        return sb.toString();
                    }
                    if (c != '\\') {
                        sb.append(c);
                        continue;
                    }
                    if (done()) {
                        throw new ParseException("unterminated escape");
                    }
                    char esc = text.charAt(pos++);
                    switch (esc) {
                        case '"':
                            sb.append('"');
                            break;
                        case '\\':
                            sb.append('\\');
                            break;
                        case '/':
                            sb.append('/');
                            break;
                        case 'b':
                            sb.append('\b');
                            break;
                        case 'f':
                            sb.append('\f');
                            break;
                        case 'n':
                            sb.append('\n');
                            break;
                        case 'r':
                            sb.append('\r');
                            break;
                        case 't':
                            sb.append('\t');
                            break;
                        case 'u':
                            if (pos + 4 > text.length()) {
                                throw new ParseException("truncated \\u escape");
                            }
                            String hex = text.substring(pos, pos + 4);
                            pos += 4;
                            sb.append((char) Integer.parseInt(hex, 16));
                            break;
                        default:
                            throw new ParseException("bad escape \\" + esc);
                    }
                }
            }

            Number readNumber() throws ParseException {
                int start = pos;
                if (!done() && (text.charAt(pos) == '-' || text.charAt(pos) == '+')) {
                    pos++;
                }
                boolean decimal = false;
                while (!done()) {
                    char c = text.charAt(pos);
                    if (c >= '0' && c <= '9') {
                        pos++;
                    } else if (c == '.' || c == 'e' || c == 'E' || c == '-' || c == '+') {
                        decimal = decimal || c == '.' || c == 'e' || c == 'E';
                        pos++;
                    } else {
                        break;
                    }
                }
                String raw = text.substring(start, pos);
                if (raw.isEmpty()) {
                    throw new ParseException("expected value at offset " + start);
                }
                try {
                    return decimal ? (Number) Double.parseDouble(raw) : (Number) Long.parseLong(raw);
                } catch (NumberFormatException err) {
                    throw new ParseException("bad number " + raw);
                }
            }

            void readLiteral(String literal) throws ParseException {
                if (!text.startsWith(literal, pos)) {
                    throw new ParseException("expected " + literal + " at offset " + pos);
                }
                pos += literal.length();
            }
        }
    }

    // ------------------------------------------------------------- map utils

    static Map<String, Object> map(Object... kv) {
        Map<String, Object> map = new LinkedHashMap<>();
        for (int i = 0; i + 1 < kv.length; i += 2) {
            map.put(String.valueOf(kv[i]), kv[i + 1]);
        }
        return map;
    }

    static List<Object> list(Object... values) {
        return new ArrayList<>(Arrays.asList(values));
    }

    static String str(Map<String, Object> params, String key) {
        Object value = params.get(key);
        return value instanceof String ? (String) value : null;
    }

    static String str(Map<String, Object> params, String key, String fallback) {
        String value = str(params, key);
        return value == null ? fallback : value;
    }

    static int intParam(Map<String, Object> params, String key, int fallback) {
        Object value = params.get(key);
        if (value instanceof Number) {
            return ((Number) value).intValue();
        }
        if (value instanceof String) {
            try {
                return Integer.parseInt((String) value);
            } catch (NumberFormatException ignored) {
                return fallback;
            }
        }
        return fallback;
    }

    static boolean boolParam(Map<String, Object> params, String key, boolean fallback) {
        Object value = params.get(key);
        if (value instanceof Boolean) {
            return (Boolean) value;
        }
        if (value instanceof String) {
            return Boolean.parseBoolean((String) value);
        }
        return fallback;
    }

    static boolean blank(String value) {
        return value == null || value.trim().isEmpty();
    }

    static String firstNonBlank(String first, String second) {
        return blank(first) ? second : first;
    }

    // --------------------------------------------------------------- errors

    static final class RpcException extends Exception {
        final int code;
        final Map<String, Object> data;

        RpcException(int code, String message, Map<String, Object> data) {
            super(message);
            this.code = code;
            this.data = data;
        }

        static RpcException invalidParams(String reason, String message) {
            return new RpcException(-32602, "INVALID_PARAMS: " + message, map("reason", reason));
        }

        static RpcException security(String reason, String message) {
            return new RpcException(-32003, "SECURITY_VIOLATION: " + message, map("reason", reason));
        }

        static RpcException conflict(String reason, String message, Map<String, Object> extra) {
            Map<String, Object> data = map("reason", reason);
            data.putAll(extra);
            return new RpcException(-32001, "CONFLICT_DETECTED: " + message, data);
        }

        static RpcException syntax(String message, String detail) {
            return new RpcException(-32002, "SYNTAX_ERROR: " + message,
                    map("reason", "syntax_error", "detail", detail == null ? "" : detail));
        }

        static RpcException unsupported(String reason, String message) {
            return new RpcException(-32006, "UNSUPPORTED_CAPABILITY: " + message, map("reason", reason));
        }

        static RpcException permission(String reason, String message) {
            return new RpcException(-32007, "PERMISSION_DENIED: " + message, map("reason", reason));
        }

        static RpcException resourceNotFound(String reason, String message) {
            return new RpcException(-32009, "RESOURCE_NOT_FOUND: " + message, map("reason", reason));
        }

        /** §3.2 (wire 1.8.0): the per-session request budget is exhausted. */
        static RpcException rateLimited(String message, Map<String, Object> extra) {
            Map<String, Object> data = map("reason", "rate_limited");
            data.putAll(extra);
            return new RpcException(-32012, "RATE_LIMITED: " + message, data);
        }

        static RpcException validation(String reason, String message, Map<String, Object> extra) {
            Map<String, Object> data = map("reason", reason);
            if (extra != null) {
                data.putAll(extra);
            }
            return new RpcException(-32011, "VALIDATION_FAILED: " + message, data);
        }

        static RpcException runtimeUnavailable(String reason, String message) {
            return new RpcException(-32008, "RUNTIME_UNAVAILABLE: " + message, map("reason", reason));
        }

        static RpcException internal(String message) {
            return new RpcException(-32603, "INTERNAL_ERROR: " + message, map("reason", "internal_error"));
        }
    }

    // ------------------------------------------------------------- workspace

    static final class Workspace {
        final Path root;

        Workspace(Path root) throws IOException {
            this.root = root.toRealPath();
            if (!Files.isDirectory(this.root)) {
                throw new IOException("not a directory: " + this.root);
            }
        }

        /** Resolves a client-supplied path inside the jail or throws -32003/-32602. */
        Path resolve(String userPath) throws RpcException {
            if (blank(userPath)) {
                throw RpcException.invalidParams("path_required", "path is required");
            }
            Path candidate;
            try {
                Path raw = Paths.get(userPath);
                candidate = (raw.isAbsolute() ? raw : root.resolve(raw)).normalize().toAbsolutePath();
            } catch (RuntimeException err) {
                throw RpcException.security("invalid_path", "cannot parse path " + userPath);
            }
            Path real = realish(candidate);
            if (!real.startsWith(root)) {
                throw RpcException.security("path_traversal",
                        "path traversal blocked: " + userPath + " escapes the workspace boundary");
            }
            if (sensitive(candidate) || sensitive(real)) {
                throw RpcException.security("sensitive_path",
                        "access to a credential or VCS-internal path is refused: " + userPath);
            }
            return real;
        }

        /**
         * Resolves through symlinks component by component, then appends the
         * missing tail. A *dangling* link is resolved too: treating it as a
         * missing component re-appended it lexically, so `escape/new.java`
         * (escape -> outside) wrote outside the workspace.
         */
        static Path realish(Path candidate) throws RpcException {
            return realish(candidate, new java.util.HashSet<>());
        }

        private static Path realish(Path candidate, java.util.Set<Path> seen) throws RpcException {
            Path absolute = candidate.toAbsolutePath().normalize();
            Path current = absolute.getRoot() == null ? Paths.get("") : absolute.getRoot();
            int count = absolute.getNameCount();
            for (int index = 0; index < count; index++) {
                Path next = current.resolve(absolute.getName(index));
                if (Files.isSymbolicLink(next)) {
                    Path linkKey = next.toAbsolutePath().normalize();
                    if (!seen.add(linkKey)) {
                        throw RpcException.security("path_traversal",
                                "symlink loop blocked: " + candidate);
                    }
                    try {
                        // returnFinalTarget semantics: toRealPath follows the chain.
                        current = next.toRealPath();
                    } catch (IOException dangling) {
                        // A dangling link: resolve its immediate target ourselves.
                        try {
                            Path target = Files.readSymbolicLink(next);
                            Path resolvedTarget = target.isAbsolute()
                                    ? target
                                    : next.getParent().resolve(target);
                            current = realish(resolvedTarget, seen);
                        } catch (IOException | RuntimeException err) {
                            throw RpcException.security("path_traversal",
                                    "cannot resolve symlink inside the workspace: " + candidate);
                        }
                    }
                    continue;
                }
                if (!Files.exists(next, java.nio.file.LinkOption.NOFOLLOW_LINKS)) {
                    // Missing tail: no remaining component can be a link.
                    Path missing = next;
                    for (int rest = index + 1; rest < count; rest++) {
                        missing = missing.resolve(absolute.getName(rest));
                    }
                    return missing.normalize();
                }
                current = next;
            }
            return current.normalize();
        }

        static final Set<String> SENSITIVE_ENV_ALLOWLIST = new HashSet<>(Arrays.asList(
                ".env.example", ".env.sample", ".env.template"));
        static final Set<String> SENSITIVE_EXACT_BASENAMES = new HashSet<>(Arrays.asList(
                ".npmrc", ".pypirc", ".netrc", "credentials.json", "service_account.json",
                "secrets.json", "secrets.yaml", "secrets.yml"));
        static final String[] SENSITIVE_KEY_PREFIXES = { "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519" };
        static final String[] SENSITIVE_EXTENSIONS = { ".pem", ".key", ".p12", ".pfx", ".jks", ".keystore" };

        static boolean sensitive(Path path) {
            String unix = path.toString().replace('\\', '/');
            String[] rawParts = unix.split("/");
            List<String> parts = new ArrayList<>();
            for (String p : rawParts) {
                if (!p.isEmpty()) {
                    parts.add(p.toLowerCase(Locale.ROOT));
                }
            }
            if (parts.isEmpty()) {
                return false;
            }
            if (parts.contains(".git")) {
                return true;
            }
            for (int i = 0; i + 1 < parts.size(); i++) {
                if (".tokensafe".equals(parts.get(i)) && "keys".equals(parts.get(i + 1))) {
                    return true;
                }
            }
            String base = parts.get(parts.size() - 1);
            if (base.startsWith(".env") && !SENSITIVE_ENV_ALLOWLIST.contains(base)) {
                return true;
            }
            if (SENSITIVE_EXACT_BASENAMES.contains(base)) {
                return true;
            }
            for (String prefix : SENSITIVE_KEY_PREFIXES) {
                if (base.startsWith(prefix)) {
                    return true;
                }
            }
            for (String ext : SENSITIVE_EXTENSIONS) {
                if (base.endsWith(ext)) {
                    return true;
                }
            }
            return false;
        }

        String relative(Path file) {
            try {
                return root.relativize(file.toAbsolutePath().normalize()).toString().replace('\\', '/');
            } catch (RuntimeException err) {
                return file.toString();
            }
        }

        Path backup(Path file) throws IOException {
            byte[] previous = Files.readAllBytes(file);
            String rel = relative(file);
            String stamp = DateTimeFormatter.ofPattern("yyyyMMddHHmmssSSS")
                    .withZone(ZoneOffset.UTC).format(Instant.now());
            Path backup = root.resolve(".tokensafe").resolve("backups").resolve(rel + "." + stamp + ".bak");
            createPrivateDir(backup.getParent());
            writePrivateFile(backup, previous);
            return backup;
        }

        void atomicWrite(Path file, byte[] bytes) throws IOException {
            Path dir = file.getParent();
            if (dir != null) {
                Files.createDirectories(dir);
            }
            Set<java.nio.file.attribute.PosixFilePermission> existingPerms = null;
            try {
                if (Files.exists(file)) {
                    existingPerms = Files.getPosixFilePermissions(file);
                }
            } catch (UnsupportedOperationException | IOException ignored) {
                existingPerms = null;
            }
            Path tmp = dir.resolve("." + file.getFileName() + ".oumv-" + randomHex(6) + ".tmp");
            try {
                Files.write(tmp, bytes, java.nio.file.StandardOpenOption.CREATE_NEW,
                        java.nio.file.StandardOpenOption.WRITE);
                if (existingPerms != null) {
                    try {
                        Files.setPosixFilePermissions(tmp, existingPerms);
                    } catch (UnsupportedOperationException | IOException ignored) {
                    }
                }
                try {
                    Files.move(tmp, file, StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING);
                } catch (IOException atomicFailed) {
                    Files.move(tmp, file, StandardCopyOption.REPLACE_EXISTING);
                }
            } catch (IOException err) {
                try {
                    Files.deleteIfExists(tmp);
                } catch (IOException ignored) {
                }
                throw err;
            }
        }
    }

    static String sha256(byte[] bytes) {
        try {
            MessageDigest digest = MessageDigest.getInstance("SHA-256");
            return "sha256:" + toHex(digest.digest(bytes));
        } catch (Exception err) {
            throw new IllegalStateException("SHA-256 unavailable", err);
        }
    }

    static String toHex(byte[] bytes) {
        StringBuilder sb = new StringBuilder(bytes.length * 2);
        for (byte b : bytes) {
            sb.append(Character.forDigit((b >> 4) & 0xF, 16));
            sb.append(Character.forDigit(b & 0xF, 16));
        }
        return sb.toString();
    }

    static final SecureRandom RANDOM = new SecureRandom();

    static String randomHex(int bytes) {
        byte[] buf = new byte[bytes];
        RANDOM.nextBytes(buf);
        return toHex(buf);
    }

    // ------------------------------------------------------------- source text

    static final class SourceText {
        final String text;
        final int[] starts;

        SourceText(String text) {
            this.text = text;
            List<Integer> acc = new ArrayList<>();
            acc.add(0);
            for (int i = 0; i < text.length(); i++) {
                if (text.charAt(i) == '\n') {
                    acc.add(i + 1);
                }
            }
            starts = new int[acc.size()];
            for (int i = 0; i < acc.size(); i++) {
                starts[i] = acc.get(i);
            }
        }

        int lineCount() {
            return starts.length;
        }

        int lineOf(int offset) {
            int target = Math.max(0, Math.min(offset, text.length()));
            int lo = 0;
            int hi = starts.length - 1;
            while (lo < hi) {
                int mid = (lo + hi + 1) >>> 1;
                if (starts[mid] <= target) {
                    lo = mid;
                } else {
                    hi = mid - 1;
                }
            }
            return lo + 1;
        }

        int startOfLine(int offset) {
            return starts[lineOf(offset) - 1];
        }

        /** Offset of the newline that ends the line containing `offset`, or EOF. */
        int endOfLine(int offset) {
            int line = lineOf(offset);
            return line < starts.length ? starts[line] - 1 : text.length();
        }

        String slice(int startLine, int endLine) {
            int fromLine = Math.max(1, Math.min(startLine, lineCount()));
            int toLine = Math.max(fromLine, Math.min(endLine, lineCount()));
            int from = starts[fromLine - 1];
            int to = toLine >= lineCount() ? text.length() : starts[toLine] - 1;
            if (to < from) {
                to = from;
            }
            return text.substring(from, to);
        }
    }

    // ------------------------------------------------------- java scanning

    static final class Ann {
        final String name;
        final String rawArgs;
        final int start;

        Ann(String name, String rawArgs, int start) {
            this.name = name;
            this.rawArgs = rawArgs;
            this.start = start;
        }
    }

    static final class Member {
        final String kind; // "type" | "method"
        final String owner;
        final String name;
        final String rel;
        final int startOffset;
        final int endOffset;
        final int startLine;
        final int endLine;
        final int declStart;
        final int parenOpen;
        final int parenClose;
        final List<Ann> anns;

        Member(String kind, String owner, String name, String rel, int startOffset, int endOffset,
                int startLine, int endLine, int declStart, int parenOpen, int parenClose, List<Ann> anns) {
            this.kind = kind;
            this.owner = owner;
            this.name = name;
            this.rel = rel;
            this.startOffset = startOffset;
            this.endOffset = endOffset;
            this.startLine = startLine;
            this.endLine = endLine;
            this.declStart = declStart;
            this.parenOpen = parenOpen;
            this.parenClose = parenClose;
            this.anns = anns;
        }

        String symbol() {
            return owner == null || owner.isEmpty() ? name : owner + "#" + name;
        }
    }

    static final class FieldInfo {
        final String owner;
        final String name;
        final String type;

        FieldInfo(String owner, String name, String type) {
            this.owner = owner;
            this.name = name;
            this.type = type;
        }
    }

    static final class FileModel {
        final String rel;
        final Path path;
        final String text;
        final char[] mask;
        final SourceText source;
        final List<Member> types = new ArrayList<>();
        final List<Member> methods = new ArrayList<>();
        final List<FieldInfo> fields = new ArrayList<>();

        FileModel(String rel, Path path, String text) {
            this.rel = rel;
            this.path = path;
            this.text = text;
            this.mask = maskJava(text);
            this.source = new SourceText(text);
        }
    }

    static char[] maskJava(String text) {
        int n = text.length();
        char[] mask = text.toCharArray();
        int state = 0; // 0 code, 1 line comment, 2 block comment, 3 string, 4 char, 5 text block
        for (int i = 0; i < n; i++) {
            char c = text.charAt(i);
            switch (state) {
                case 0:
                    if (c == '/' && i + 1 < n && text.charAt(i + 1) == '/') {
                        mask[i] = ' ';
                        mask[i + 1] = ' ';
                        i++;
                        state = 1;
                    } else if (c == '/' && i + 1 < n && text.charAt(i + 1) == '*') {
                        mask[i] = ' ';
                        mask[i + 1] = ' ';
                        i++;
                        state = 2;
                    } else if (c == '"' && i + 2 < n && text.charAt(i + 1) == '"' && text.charAt(i + 2) == '"') {
                        mask[i] = ' ';
                        mask[i + 1] = ' ';
                        mask[i + 2] = ' ';
                        i += 2;
                        state = 5;
                    } else if (c == '"') {
                        mask[i] = ' ';
                        state = 3;
                    } else if (c == '\'') {
                        mask[i] = ' ';
                        state = 4;
                    }
                    break;
                case 1:
                    if (c == '\n') {
                        state = 0;
                    } else {
                        mask[i] = ' ';
                    }
                    break;
                case 2:
                    if (c == '*' && i + 1 < n && text.charAt(i + 1) == '/') {
                        mask[i] = ' ';
                        mask[i + 1] = ' ';
                        i++;
                        state = 0;
                    } else if (c != '\n') {
                        mask[i] = ' ';
                    }
                    break;
                case 3:
                case 4:
                    if (c == '\\') {
                        mask[i] = ' ';
                        if (i + 1 < n) {
                            if (text.charAt(i + 1) != '\n') {
                                mask[i + 1] = ' ';
                            }
                            i++;
                        }
                    } else if ((state == 3 && c == '"') || (state == 4 && c == '\'')) {
                        mask[i] = ' ';
                        state = 0;
                    } else if (c != '\n') {
                        mask[i] = ' ';
                    }
                    break;
                case 5:
                    if (c == '"' && i + 2 < n && text.charAt(i + 1) == '"' && text.charAt(i + 2) == '"') {
                        mask[i] = ' ';
                        mask[i + 1] = ' ';
                        mask[i + 2] = ' ';
                        i += 2;
                        state = 0;
                    } else if (c != '\n') {
                        mask[i] = ' ';
                    }
                    break;
                default:
                    break;
            }
        }
        return mask;
    }

    static int skipWs(String mask, int i, int end) {
        while (i < end && Character.isWhitespace(mask.charAt(i))) {
            i++;
        }
        return i;
    }

    static String readIdent(String mask, int i, int end) {
        if (i >= end || !Character.isJavaIdentifierStart(mask.charAt(i))) {
            return null;
        }
        int start = i;
        while (i < end && Character.isJavaIdentifierPart(mask.charAt(i))) {
            i++;
        }
        return mask.substring(start, i);
    }

    static String lastIdentBefore(String mask, int index, int floor) {
        int i = index - 1;
        while (i >= floor && Character.isWhitespace(mask.charAt(i))) {
            i--;
        }
        int end = i + 1;
        while (i >= floor && Character.isJavaIdentifierPart(mask.charAt(i))) {
            i--;
        }
        if (end <= i + 1) {
            return null;
        }
        String ident = mask.substring(i + 1, end);
        return ident.isEmpty() ? null : ident;
    }

    static int matchParen(String mask, int open, int end) {
        int depth = 0;
        for (int i = open; i < end; i++) {
            char c = mask.charAt(i);
            if (c == '(') {
                depth++;
            } else if (c == ')') {
                depth--;
                if (depth == 0) {
                    return i;
                }
            }
        }
        return -1;
    }

    static int matchBrace(String mask, int open, int end) {
        int depth = 0;
        for (int i = open; i < end; i++) {
            char c = mask.charAt(i);
            if (c == '{') {
                depth++;
            } else if (c == '}') {
                depth--;
                if (depth == 0) {
                    return i;
                }
            }
        }
        return -1;
    }

    static final Pattern STRING_LITERAL = Pattern.compile("\"((?:[^\"\\\\]|\\\\.)*)\"");
    static final Pattern REQUEST_METHOD = Pattern.compile(
            "RequestMethod\\s*\\.\\s*(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS|TRACE)");
    static final Pattern NAMED_STRING_ATTR = Pattern.compile("\\b(value|path)\\s*=\\s*");

    static Ann readAnnotation(String mask, String text, int at, int end) {
        int i = at + 1;
        StringBuilder sb = new StringBuilder();
        while (i < end) {
            char c = mask.charAt(i);
            if (Character.isJavaIdentifierPart(c) || c == '.') {
                sb.append(c);
                i++;
            } else {
                break;
            }
        }
        String qualified = sb.toString();
        String simple = qualified;
        int dot = qualified.lastIndexOf('.');
        if (dot >= 0) {
            simple = qualified.substring(dot + 1);
        }
        String rawArgs = null;
        int p = skipWs(mask, i, end);
        if (p < end && mask.charAt(p) == '(') {
            int close = matchParen(mask, p, end);
            if (close > 0) {
                rawArgs = text.substring(p + 1, close);
            }
        }
        return new Ann(simple, rawArgs, at);
    }

    static String unescapeJavaString(String raw) {
        StringBuilder sb = new StringBuilder(raw.length());
        for (int i = 0; i < raw.length(); i++) {
            char c = raw.charAt(i);
            if (c != '\\' || i + 1 >= raw.length()) {
                sb.append(c);
                continue;
            }
            char next = raw.charAt(++i);
            switch (next) {
                case 'n':
                    sb.append('\n');
                    break;
                case 't':
                    sb.append('\t');
                    break;
                case 'r':
                    sb.append('\r');
                    break;
                case '"':
                    sb.append('"');
                    break;
                case '\'':
                    sb.append('\'');
                    break;
                case '\\':
                    sb.append('\\');
                    break;
                case 'u':
                    if (i + 4 < raw.length()) {
                        sb.append((char) Integer.parseInt(raw.substring(i + 1, i + 5), 16));
                        i += 4;
                    }
                    break;
                default:
                    sb.append(next);
            }
        }
        return sb.toString();
    }

    static String firstStringAfter(String raw, int from) {
        Matcher matcher = STRING_LITERAL.matcher(raw);
        matcher.region(Math.min(from, raw.length()), raw.length());
        if (matcher.find()) {
            return unescapeJavaString(matcher.group(1));
        }
        return "";
    }

    /** Path of a mapping annotation; prefers the named `value`/`path` attribute. */
    static String annPath(Ann ann) {
        if (ann == null || ann.rawArgs == null) {
            return "";
        }
        String raw = ann.rawArgs;
        Matcher named = NAMED_STRING_ATTR.matcher(raw);
        if (named.find()) {
            return firstStringAfter(raw, named.end());
        }
        int eq = raw.indexOf('=');
        if (eq >= 0) {
            int firstQuote = raw.indexOf('"');
            if (firstQuote < 0 || firstQuote > eq) {
                return "";
            }
        }
        return firstStringAfter(raw, 0);
    }

    static List<String> annVerbs(Ann ann) {
        List<String> verbs = new ArrayList<>();
        if (ann == null || ann.rawArgs == null) {
            return verbs;
        }
        Matcher matcher = REQUEST_METHOD.matcher(ann.rawArgs);
        while (matcher.find()) {
            verbs.add(matcher.group(1));
        }
        return verbs;
    }

    static Ann findAnn(List<Ann> anns, String name) {
        for (Ann ann : anns) {
            if (ann.name.equals(name)) {
                return ann;
            }
        }
        return null;
    }

    static Ann findAnnAny(List<Ann> anns, String... names) {
        for (Ann ann : anns) {
            for (String name : names) {
                if (ann.name.equals(name)) {
                    return ann;
                }
            }
        }
        return null;
    }

    static boolean hasAnn(List<Ann> anns, String... names) {
        for (Ann ann : anns) {
            for (String name : names) {
                if (ann.name.equals(name)) {
                    return true;
                }
            }
        }
        return false;
    }

    static final Set<String> TYPE_KEYWORDS = new HashSet<>(Arrays.asList("class", "interface", "enum", "record"));
    static final Set<String> MODIFIERS = new HashSet<>(Arrays.asList(
            "public", "protected", "private", "static", "final", "abstract", "sealed", "non-sealed",
            "strictfp", "default", "native", "synchronized", "transient", "volatile"));

    static boolean isTypeKeywordAt(String mask, int i, int end) {
        String ident = readIdent(mask, i, end);
        return ident != null && TYPE_KEYWORDS.contains(ident);
    }

    /** Index of the `class`/`interface`/`enum`/`record` keyword after modifiers, or -1. */
    static int findTypeKeyword(String mask, int from, int to) {
        int i = from;
        while (true) {
            i = skipWs(mask, i, to);
            String ident = readIdent(mask, i, to);
            if (ident == null) {
                return -1;
            }
            if (TYPE_KEYWORDS.contains(ident)) {
                return i;
            }
            if (!MODIFIERS.contains(ident)) {
                return -1;
            }
            i += ident.length();
        }
    }

    /**
     * Scans one brace-delimited body. Annotations seen since the previous member
     * belong to the next type/method, which is how Spring ties @GetMapping to a
     * handler without a real parser.
     */
    static void scanBody(FileModel fm, int from, int to, int depth, String owner) {
        String mask = new String(fm.mask);
        SourceText st = fm.source;
        int i = from;
        List<Ann> pending = new ArrayList<>();
        while (i < to) {
            char c = mask.charAt(i);
            if (Character.isWhitespace(c)) {
                i++;
                continue;
            }
            if (c == '@') {
                Ann ann = readAnnotation(mask, fm.text, i, to);
                pending.add(ann);
                int p = skipWs(mask, ann.start + 1, to);
                // advance past the identifier and optional argument list
                int j = ann.start + 1;
                while (j < to && (Character.isJavaIdentifierPart(mask.charAt(j)) || mask.charAt(j) == '.')) {
                    j++;
                }
                j = skipWs(mask, j, to);
                if (j < to && mask.charAt(j) == '(') {
                    int close = matchParen(mask, j, to);
                    if (close > 0) {
                        j = close + 1;
                    }
                }
                i = Math.max(j, ann.start + 1);
                continue;
            }
            if (c == ';') {
                pending.clear();
                i++;
                continue;
            }
            if (c == '}') {
                pending.clear();
                i++;
                continue;
            }
            if (c == '{') {
                int close = matchBrace(mask, i, to);
                pending.clear();
                i = close > i ? close + 1 : to;
                continue;
            }

            int declStart = i;
            int kw = findTypeKeyword(mask, i, to);
            if (kw >= 0) {
                String keyword = readIdent(mask, kw, to);
                int nameStart = skipWs(mask, kw + keyword.length(), to);
                String typeName = readIdent(mask, nameStart, to);
                if (typeName != null) {
                    int bodyOpen = findTypeBodyOpen(mask, nameStart + typeName.length(), to);
                    if (bodyOpen > 0) {
                        int bodyClose = matchBrace(mask, bodyOpen, to);
                        if (bodyClose > 0) {
                            int annStart = pending.isEmpty() ? declStart : pending.get(0).start;
                            int startOffset = st.startOfLine(annStart);
                            int endOffset = st.endOfLine(bodyClose);
                            List<Ann> typeAnns = new ArrayList<>(pending);
                            Member type = new Member("type", typeName, typeName, fm.rel, startOffset, endOffset,
                                    st.lineOf(startOffset), st.lineOf(endOffset), declStart, -1, -1, typeAnns);
                            fm.types.add(type);
                            scanBody(fm, bodyOpen + 1, bodyClose, depth + 1, typeName);
                            pending.clear();
                            i = bodyClose + 1;
                            continue;
                        }
                    }
                }
            }

            // method or field
            int paren = findMemberParen(mask, i, to);
            if (paren > 0) {
                String name = lastIdentBefore(mask, paren, i);
                int parenClose = matchParen(mask, paren, to);
                if (name != null && parenClose > 0) {
                    int after = skipWs(mask, parenClose + 1, to);
                    int bodyOpen = -1;
                    int bodyClose = -1;
                    if (after < to && mask.charAt(after) == '{') {
                        bodyOpen = after;
                        bodyClose = matchBrace(mask, after, to);
                    } else if (after < to && mask.charAt(after) == ';') {
                        bodyClose = after;
                    }
                    if (bodyClose > 0) {
                        int annStart = pending.isEmpty() ? declStart : pending.get(0).start;
                        int startOffset = st.startOfLine(annStart);
                        int endOffset = st.endOfLine(bodyClose);
                        List<Ann> anns = new ArrayList<>(pending);
                        Member method = new Member("method", owner, name, fm.rel, startOffset, endOffset,
                                st.lineOf(startOffset), st.lineOf(endOffset), declStart, paren, parenClose, anns);
                        fm.methods.add(method);
                        pending.clear();
                        i = bodyClose + 1;
                        continue;
                    }
                }
            }

            // field / import / package: skip to the terminating ';' or block
            int terminator = skipToTerminator(mask, i, to);
            if (terminator < 0) {
                break;
            }
            if (mask.charAt(terminator) == ';' && owner != null) {
                addField(fm, declStart, terminator, owner);
            }
            pending.clear();
            i = terminator + 1;
        }
    }

    static int findTypeBodyOpen(String mask, int from, int to) {
        for (int i = from; i < to; i++) {
            char c = mask.charAt(i);
            if (c == '{') {
                return i;
            }
            if (c == ';') {
                return -1;
            }
        }
        return -1;
    }

    static int findMemberParen(String mask, int from, int to) {
        int paren = 0;
        int bracket = 0;
        for (int i = from; i < to; i++) {
            char c = mask.charAt(i);
            if (c == '@') {
                int j = i + 1;
                while (j < to && (Character.isJavaIdentifierPart(mask.charAt(j)) || mask.charAt(j) == '.')) {
                    j++;
                }
                j = skipWs(mask, j, to);
                if (j < to && mask.charAt(j) == '(') {
                    int close = matchParen(mask, j, to);
                    i = close > 0 ? close : to;
                } else {
                    i = j - 1;
                }
                continue;
            }
            if (c == '=' && paren == 0 && bracket == 0) {
                return -1;
            }
            if (c == '(') {
                if (paren == 0 && bracket == 0) {
                    return i;
                }
                paren++;
            } else if (c == ')') {
                paren--;
            } else if (c == '[') {
                bracket++;
            } else if (c == ']') {
                bracket--;
            } else if (c == '{' || c == '}' || c == ';') {
                if (paren == 0 && bracket == 0) {
                    return -1;
                }
            }
        }
        return -1;
    }

    static int skipToTerminator(String mask, int from, int to) {
        int paren = 0;
        int bracket = 0;
        for (int i = from; i < to; i++) {
            char c = mask.charAt(i);
            if (c == '(') {
                paren++;
            } else if (c == ')') {
                paren--;
            } else if (c == '[') {
                bracket++;
            } else if (c == ']') {
                bracket--;
            } else if (paren == 0 && bracket == 0) {
                if (c == ';') {
                    return i;
                }
                if (c == '{') {
                    int close = matchBrace(mask, i, to);
                    return close < 0 ? -1 : close;
                }
                if (c == '}') {
                    return i;
                }
            }
        }
        return -1;
    }

    static void addField(FileModel fm, int declStart, int semi, String owner) {
        String segment = fm.text.substring(declStart, semi);
        int eq = segment.indexOf('=');
        String head = (eq >= 0 ? segment.substring(0, eq) : segment).trim();
        if (head.isEmpty()) {
            return;
        }
        int nameStart = head.length();
        while (nameStart > 0 && Character.isJavaIdentifierPart(head.charAt(nameStart - 1))) {
            nameStart--;
        }
        String name = head.substring(nameStart);
        String type = head.substring(0, nameStart).trim();
        if (name.isEmpty() || type.isEmpty()) {
            return;
        }
        fm.fields.add(new FieldInfo(owner, name, type));
    }

    // ------------------------------------------------------- java syntax

    static final class SyntaxResult {
        final String status;
        final String tool;
        final String error;

        SyntaxResult(String status, String tool, String error) {
            this.status = status;
            this.tool = tool;
            this.error = error;
        }

        Map<String, Object> toMap() {
            Map<String, Object> map = map("status", status, "tool", tool);
            if (error != null && !error.isEmpty()) {
                map.put("error", error);
            }
            return map;
        }
    }

    /**
     * Structural Java pre-flight: brace/paren/bracket balance plus string, char,
     * line-comment, block-comment and text-block termination. This is deliberately
     * NOT a full Java parser (no Spring jars, no compiler in the loop) and says so
     * in the `tool` field. It rejects the conformance broken content while accepting
     * a partially-rewritten file that still balances.
     */
    static SyntaxResult javaSyntaxCheck(String text) {
        Deque<Character> stack = new ArrayDeque<>();
        Deque<Integer> lines = new ArrayDeque<>();
        int line = 1;
        int state = 0; // 0 code, 1 line comment, 2 block comment, 3 string, 4 char, 5 text block
        for (int i = 0; i < text.length(); i++) {
            char c = text.charAt(i);
            if (c == '\n') {
                line++;
            }
            switch (state) {
                case 0:
                    if (c == '/' && i + 1 < text.length() && text.charAt(i + 1) == '/') {
                        i++;
                        state = 1;
                    } else if (c == '/' && i + 1 < text.length() && text.charAt(i + 1) == '*') {
                        i++;
                        state = 2;
                    } else if (c == '"' && i + 2 < text.length() && text.charAt(i + 1) == '"'
                            && text.charAt(i + 2) == '"') {
                        i += 2;
                        state = 5;
                    } else if (c == '"') {
                        state = 3;
                    } else if (c == '\'') {
                        state = 4;
                    } else if (c == '{' || c == '(' || c == '[') {
                        stack.push(c == '{' ? '}' : (c == '(' ? ')' : ']'));
                        lines.push(line);
                    } else if (c == '}' || c == ')' || c == ']') {
                        if (stack.isEmpty()) {
                            return new SyntaxResult("failed", "jdk/brace-balance",
                                    "unexpected '" + c + "' at line " + line);
                        }
                        char expected = stack.pop();
                        lines.pop();
                        if (expected != c) {
                            return new SyntaxResult("failed", "jdk/brace-balance",
                                    "mismatched '" + c + "' at line " + line + " (expected '" + expected + "')");
                        }
                    }
                    break;
                case 1:
                    if (c == '\n') {
                        state = 0;
                    }
                    break;
                case 2:
                    if (c == '*' && i + 1 < text.length() && text.charAt(i + 1) == '/') {
                        i++;
                        state = 0;
                    }
                    break;
                case 3:
                case 4:
                    if (c == '\\') {
                        i++;
                    } else if ((state == 3 && c == '"') || (state == 4 && c == '\'')) {
                        state = 0;
                    }
                    break;
                case 5:
                    if (c == '"' && i + 2 < text.length() && text.charAt(i + 1) == '"'
                            && text.charAt(i + 2) == '"') {
                        i += 2;
                        state = 0;
                    }
                    break;
                default:
                    break;
            }
        }
        if (state == 2) {
            return new SyntaxResult("failed", "jdk/brace-balance", "unterminated block comment");
        }
        if (state == 3) {
            return new SyntaxResult("failed", "jdk/brace-balance", "unterminated string literal");
        }
        if (state == 4) {
            return new SyntaxResult("failed", "jdk/brace-balance", "unterminated char literal");
        }
        if (state == 5) {
            return new SyntaxResult("failed", "jdk/brace-balance", "unterminated text block");
        }
        if (!stack.isEmpty()) {
            return new SyntaxResult("failed", "jdk/brace-balance",
                    "unclosed '" + stack.peek() + "' opened at line " + lines.peek());
        }
        return new SyntaxResult("passed", "jdk/brace-balance", "");
    }

    // ------------------------------------------------------------- routes

    static final class Route {
        final String method;
        final String path;
        final String handler;
        final String rel;
        final int startLine;
        final int endLine;
        final String className;

        Route(String method, String path, String handler, String rel, int startLine, int endLine, String className) {
            this.method = method;
            this.path = path;
            this.handler = handler;
            this.rel = rel;
            this.startLine = startLine;
            this.endLine = endLine;
            this.className = className;
        }

        Map<String, Object> toMap() {
            return map(
                    "method", method,
                    "path", path,
                    "handlerName", handler,
                    "file", rel,
                    "className", className,
                    "startLine", startLine,
                    "endLine", endLine);
        }
    }

    static final Map<String, String> MAPPING_VERBS = new LinkedHashMap<>();

    static {
        MAPPING_VERBS.put("GetMapping", "GET");
        MAPPING_VERBS.put("PostMapping", "POST");
        MAPPING_VERBS.put("PutMapping", "PUT");
        MAPPING_VERBS.put("PatchMapping", "PATCH");
        MAPPING_VERBS.put("DeleteMapping", "DELETE");
    }

    static String joinPaths(String base, String sub) {
        String left = base == null ? "" : base.trim();
        String right = sub == null ? "" : sub.trim();
        if (left.isEmpty() && right.isEmpty()) {
            return "/";
        }
        if (left.isEmpty()) {
            return right.startsWith("/") ? right : "/" + right;
        }
        if (right.isEmpty()) {
            return left.startsWith("/") ? left : "/" + left;
        }
        if (left.endsWith("/") && right.startsWith("/")) {
            return left + right.substring(1);
        }
        if (!left.endsWith("/") && !right.startsWith("/")) {
            return left + "/" + right;
        }
        return left + right;
    }

    static List<Route> routesForFile(FileModel fm) {
        List<Route> routes = new ArrayList<>();
        for (Member type : fm.types) {
            if (!hasAnn(type.anns, "RestController", "Controller")) {
                continue;
            }
            Ann baseAnn = findAnn(type.anns, "RequestMapping");
            String basePath = annPath(baseAnn);
            List<String> classVerbs = annVerbs(baseAnn);
            for (Member method : fm.methods) {
                if (!type.name.equals(method.owner)) {
                    continue;
                }
                Ann mapping = findAnnAny(method.anns, "GetMapping", "PostMapping", "PutMapping",
                        "PatchMapping", "DeleteMapping", "RequestMapping");
                if (mapping == null) {
                    continue;
                }
                String subPath = annPath(mapping);
                List<String> verbs = new ArrayList<>();
                if (MAPPING_VERBS.containsKey(mapping.name)) {
                    verbs.add(MAPPING_VERBS.get(mapping.name));
                } else {
                    verbs.addAll(annVerbs(mapping));
                    if (verbs.isEmpty()) {
                        verbs.addAll(classVerbs);
                    }
                    if (verbs.isEmpty()) {
                        verbs.add("ANY");
                    }
                }
                String path = joinPaths(basePath, subPath);
                for (String verb : new LinkedHashSet<>(verbs)) {
                    routes.add(new Route(verb, path, method.owner + "#" + method.name, fm.rel,
                            method.startLine, method.endLine, type.name));
                }
            }
        }
        return routes;
    }

    // ------------------------------------------------------- member lookup

    static Member resolveSymbol(FileModel fm, String symbol) {
        String s = symbol == null ? "" : symbol.trim();
        if (s.isEmpty()) {
            return null;
        }
        String owner = null;
        String name = s;
        int hash = s.lastIndexOf('#');
        if (hash > 0 && hash < s.length() - 1) {
            owner = s.substring(0, hash);
            name = s.substring(hash + 1);
        } else {
            int dot = s.lastIndexOf('.');
            if (dot > 0 && dot < s.length() - 1 && Character.isUpperCase(s.charAt(dot + 1))) {
                owner = s.substring(0, dot);
                name = s.substring(dot + 1);
            }
        }
        if (owner != null) {
            int dot = owner.lastIndexOf('.');
            String simpleOwner = dot >= 0 ? owner.substring(dot + 1) : owner;
            for (Member type : fm.types) {
                if (type.name.equals(simpleOwner) && name.equals(type.name)) {
                    return type;
                }
            }
            for (Member method : fm.methods) {
                if (name.equals(method.name) && simpleOwner.equals(method.owner)) {
                    return method;
                }
            }
            // "Owner#symbol" where symbol is a field, or an unqualified type in a package
            return null;
        }
        for (Member type : fm.types) {
            if (type.name.equals(name)) {
                return type;
            }
        }
        Member unique = null;
        for (Member method : fm.methods) {
            if (method.name.equals(name)) {
                if (unique != null) {
                    return null; // ambiguous: never silently pick one overload
                }
                unique = method;
            }
        }
        return unique;
    }

    static List<Map<String, Object>> parseParams(FileModel fm, Member method) {
        List<Map<String, Object>> params = new ArrayList<>();
        if (method.parenOpen < 0 || method.parenClose <= method.parenOpen) {
            return params;
        }
        String raw = fm.text.substring(method.parenOpen + 1, method.parenClose);
        for (String chunk : splitTopLevel(raw, ',')) {
            String param = chunk.trim();
            if (param.isEmpty()) {
                continue;
            }
            List<String> annotations = new ArrayList<>();
            String where = null;
            String declaredName = null;
            Matcher matcher = Pattern.compile("@\\s*([A-Za-z_][A-Za-z0-9_.]*)").matcher(param);
            while (matcher.find()) {
                String simple = matcher.group(1);
                int dot = simple.lastIndexOf('.');
                if (dot >= 0) {
                    simple = simple.substring(dot + 1);
                }
                annotations.add("@" + simple);
                if (simple.equals("PathVariable")) {
                    where = "path";
                } else if (simple.equals("RequestParam") || simple.equals("RequestHeader")) {
                    where = simple.equals("RequestParam") ? "query" : "header";
                } else if (simple.equals("RequestBody")) {
                    where = "body";
                }
                String value = firstStringAfter(param.substring(matcher.start()), 0);
                if (!value.isEmpty()) {
                    declaredName = value;
                }
            }
            String head = stripAnnotations(param);
            int eq = head.indexOf('=');
            if (eq >= 0) {
                head = head.substring(0, eq);
            }
            head = head.trim();
            int nameStart = head.length();
            while (nameStart > 0 && Character.isJavaIdentifierPart(head.charAt(nameStart - 1))) {
                nameStart--;
            }
            String inferred = head.substring(nameStart).trim();
            String type = head.substring(0, nameStart);
            Matcher types = Pattern.compile("([A-Za-z_$][A-Za-z0-9_$.<>\\[\\], ?]*)$").matcher(type.trim());
            String typeText = types.find() ? types.group(1).trim() : type.trim();
            String name = declaredName != null ? declaredName : inferred;
            if (name.isEmpty()) {
                continue;
            }
            Map<String, Object> entry = map("name", name, "type", typeText);
            if (where != null) {
                entry.put("in", where);
            }
            if (!annotations.isEmpty()) {
                entry.put("annotations", annotations);
            }
            params.add(entry);
        }
        return params;
    }

    /** Removes @Annotation and @Annotation(...) prefixes so a parameter's type/name survive. */
    static String stripAnnotations(String text) {
        StringBuilder out = new StringBuilder(text.length());
        int i = 0;
        while (i < text.length()) {
            char c = text.charAt(i);
            if (c != '@') {
                out.append(c);
                i++;
                continue;
            }
            i++;
            while (i < text.length()
                    && (Character.isJavaIdentifierPart(text.charAt(i)) || text.charAt(i) == '.')) {
                i++;
            }
            int probe = i;
            while (probe < text.length() && Character.isWhitespace(text.charAt(probe))) {
                probe++;
            }
            if (probe < text.length() && text.charAt(probe) == '(') {
                int depth = 0;
                i = probe;
                while (i < text.length()) {
                    char d = text.charAt(i);
                    if (d == '(') {
                        depth++;
                    } else if (d == ')') {
                        depth--;
                        if (depth == 0) {
                            i++;
                            break;
                        }
                    }
                    i++;
                }
            }
            out.append(' ');
        }
        return out.toString();
    }

    static List<String> splitTopLevel(String text, char separator) {        List<String> parts = new ArrayList<>();
        int angle = 0;
        int paren = 0;
        int bracket = 0;
        int start = 0;
        for (int i = 0; i < text.length(); i++) {
            char c = text.charAt(i);
            if (c == '<') {
                angle++;
            } else if (c == '>') {
                angle = Math.max(0, angle - 1);
            } else if (c == '(') {
                paren++;
            } else if (c == ')') {
                paren = Math.max(0, paren - 1);
            } else if (c == '[') {
                bracket++;
            } else if (c == ']') {
                bracket = Math.max(0, bracket - 1);
            } else if (c == separator && angle == 0 && paren == 0 && bracket == 0) {
                parts.add(text.substring(start, i));
                start = i + 1;
            }
        }
        parts.add(text.substring(start));
        return parts;
    }

    // ------------------------------------------------------------- sessions

    static final class Sessions {
        final Map<String, Long> expiries = new ConcurrentHashMap<>();
        /** §3.2 (wire 1.8.0): sessionId -> {limit, windowStartMs, used}. */
        final Map<String, long[]> budgets = new ConcurrentHashMap<>();
        /** §3 (wire 1.11.0): sessionId -> sha256 of the auth token presented at handshake. */
        final Map<String, String> bindings = new ConcurrentHashMap<>();
        final long ttlSeconds;

        static final int DEFAULT_RATE_LIMIT = 600;
        static final int DEFAULT_RATE_WINDOW_SECONDS = 60;
        static final int MAX_RATE_LIMIT_REQUESTS = 10000;

        Sessions(long ttlSeconds) {
            this.ttlSeconds = ttlSeconds;
        }

        String create() {
            return create(ttlSeconds, 0);
        }

        /** §3: the client may ask for a shorter lifetime; it is clamped to 1..86400. */
        String create(long requestedTtl) {
            return create(requestedTtl, 0);
        }

        /** A requested budget only ever tightens the default (§3.2). */
        static int clampRateLimit(long requested) {
            if (requested <= 0) {
                return DEFAULT_RATE_LIMIT;
            }
            return (int) Math.min(Math.min(requested, MAX_RATE_LIMIT_REQUESTS), DEFAULT_RATE_LIMIT);
        }

        String create(long requestedTtl, long requestedLimit) {
            return create(requestedTtl, requestedLimit, "");
        }

        /** SHA-256 of the configured auth token; the empty token maps to "". */
        static String fingerprint(String token) {
            if (token == null || token.isEmpty()) {
                return "";
            }
            try {
                byte[] hash = MessageDigest.getInstance("SHA-256").digest(token.getBytes(StandardCharsets.UTF_8));
                StringBuilder out = new StringBuilder(hash.length * 2);
                for (byte value : hash) {
                    out.append(String.format("%02x", value));
                }
                return out.toString();
            } catch (Exception e) {
                return "";
            }
        }

        private void pruneExpired(long now) {
            Iterator<Map.Entry<String, Long>> it = expiries.entrySet().iterator();
            while (it.hasNext()) {
                Map.Entry<String, Long> entry = it.next();
                if (now > entry.getValue()) {
                    String expiredId = entry.getKey();
                    it.remove();
                    budgets.remove(expiredId);
                    bindings.remove(expiredId);
                }
            }
        }

        String create(long requestedTtl, long requestedLimit, String binding) {
            long now = System.currentTimeMillis();
            pruneExpired(now);
            String id = "sess-" + randomHex(8);
            long granted = Math.max(1, Math.min(86400, requestedTtl <= 0 ? ttlSeconds : requestedTtl));
            // Millisecond precision: a 1-second TTL must actually expire after ~1s.
            expiries.put(id, now + granted * 1000L);
            budgets.put(id, new long[] { clampRateLimit(requestedLimit), now, 0 });
            bindings.put(id, binding == null ? "" : binding);
            return id;
        }

        /** Reports the retry hint in ms when the budget is exhausted, -1 when allowed. */
        long consume(String id) {
            return consume(id, "");
        }

        /** Reports the retry hint in ms when the budget is exhausted, -1 when allowed. */
        long consume(String id, String binding) {
            if (blank(id)) {
                return -1;
            }
            long now = System.currentTimeMillis();
            pruneExpired(now);
            if (!binding.equals(bindings.getOrDefault(id, ""))) {
                return -1;
            }
            long[] budget = budgets.get(id);
            if (budget == null || budget[0] <= 0) {
                return -1;
            }
            synchronized (budget) {
                Long expiry = expiries.get(id);
                if (expiry != null && now > expiry) {
                    return -1;
                }
                if (now - budget[1] >= DEFAULT_RATE_WINDOW_SECONDS * 1000L) {
                    budget[1] = now;
                    budget[2] = 0;
                }
                if (budget[2] >= budget[0]) {
                    return Math.max(budget[1] + DEFAULT_RATE_WINDOW_SECONDS * 1000L - now, 1);
                }
                budget[2] += 1;
                return -1;
            }
        }

        static long clampTtl(long requested) {
            if (requested <= 0) {
                return DEFAULT_SESSION_TTL_SECONDS;
            }
            return Math.max(1, Math.min(86400, requested));
        }

        boolean validate(String id) {
            return validate(id, "");
        }

        boolean validate(String id, String binding) {
            if (blank(id)) {
                return true;
            }
            Long expiry = expiries.get(id);
            if (expiry == null) {
                return false;
            }
            if (System.currentTimeMillis() > expiry) {
                expiries.remove(id);
                budgets.remove(id);
                bindings.remove(id);
                return false;
            }
            // Wire 1.11.0: reject mismatched credential without evicting the owner's live session.
            if (!binding.equals(bindings.getOrDefault(id, ""))) {
                return false;
            }
            return true;
        }

        boolean delete(String id) {
            if (blank(id)) {
                return false;
            }
            budgets.remove(id);
            bindings.remove(id);
            return expiries.remove(id) != null;
        }
    }

    // --------------------------------------------------------------- engine

    static final class Engine {
        final Options opts;
        /** Origin / Host / CORS policy shared by every HTTP endpoint. */
        final CrossSiteGuard crossSite;
        final Workspace ws;
        final Sessions sessions = new Sessions(DEFAULT_SESSION_TTL_SECONDS);
        final Instant startedAt = Instant.now();
        final Deque<Long> internalErrors = new ArrayDeque<>();
        final Object mutateLock = new Object();
        final Object indexLock = new Object();
        final Object queryLock = new Object();
        Connection cachedDbConnection;
        String cachedDbKey;
        // §3 idempotency (wire 1.6.0): sessionId:key -> params hash + the first
        // final result, bounded by size and TTL.
        static final int IDEMPOTENCY_LIMIT = 1024;
        static final long IDEMPOTENCY_TTL_MILLIS = 3_600_000L;
        final Map<String, IdempotencyEntry> idempotency = new ConcurrentHashMap<>();
        /** Keyed requests still running: a concurrent retry waits for the first result. */
        final Map<String, CompletableFuture<Void>> keyedRequests = new ConcurrentHashMap<>();

        static final class IdempotencyEntry {
            final String paramsHash;
            final Map<String, Object> result;
            final long storedAtMillis;

            IdempotencyEntry(String paramsHash, Map<String, Object> result, long storedAtMillis) {
                this.paramsHash = paramsHash;
                this.result = result;
                this.storedAtMillis = storedAtMillis;
            }
        }
        // §3 cooperative cancellation: requestId -> cancel flag (§14 verify loops check it).
        /** §3 (wire 1.6.0): requestId -> the token a cancel can actually mark. */
        final Map<String, CancelToken> cancellations = new ConcurrentHashMap<>();
        /** Recently finished requests, so a late cancel can answer finished:true. */
        final Map<String, Long> finishedRequests = new ConcurrentHashMap<>();
        volatile String lastRequestId = "";

        /** One request that is observably executing; cancel flips the flag and kills the process. */
        static final class CancelToken {
            volatile boolean cancelled;
            volatile Process process;
        }
        volatile ScanIndex index;
        volatile String descriptorFile;
        // L4 evidence (§4.1): every real request this sidecar dispatched, bounded to
        // MAX_REQUEST_TRACES. Empty without --app-url, and never synthesised.
        final Deque<RequestTrace> traces = new ArrayDeque<>();
        final Object traceLock = new Object();

        /** One observed request execution; the wire shape of a §4.1 L4 trace. */
        static final class RequestTrace {
            final String method;
            final String path;
            final String route;
            final String handler;
            final int statusCode;
            final double durationMs;
            final String timestamp;

            RequestTrace(String method, String path, String route, String handler,
                         int statusCode, double durationMs, String timestamp) {
                this.method = method;
                this.path = path;
                this.route = route;
                this.handler = handler;
                this.statusCode = statusCode;
                this.durationMs = durationMs;
                this.timestamp = timestamp;
            }

            Map<String, Object> toMap() {
                return map(
                        "method", method,
                        "path", path,
                        "route", route,
                        "handler", handler,
                        "statusCode", statusCode,
                        "durationMs", durationMs,
                        "timestamp", timestamp);
            }
        }

        String[] observeLevels() {
            return opts.appUrl == null ? OBSERVE_LEVELS : OBSERVE_LEVELS_WITH_TRACES;
        }

        void recordTrace(RequestTrace trace) {
            synchronized (traceLock) {
                traces.addLast(trace);
                while (traces.size() > MAX_REQUEST_TRACES) {
                    traces.removeFirst();
                }
            }
        }

        List<RequestTrace> traceSnapshot() {
            synchronized (traceLock) {
                return new ArrayList<>(traces);
            }
        }

        Engine(Options options) throws IOException {
            this.opts = options;
            this.crossSite = new CrossSiteGuard(
                    CrossSiteGuard.splitList(options.allowedOrigins),
                    CrossSiteGuard.splitList(options.allowedHosts));
            this.ws = new Workspace(options.root);
        }

        // ---- index

        static final class ScanIndex {
            final List<Route> routes;
            final List<FileModel> files;

            ScanIndex(List<Route> routes, List<FileModel> files) {
                this.routes = routes;
                this.files = files;
            }
        }

        ScanIndex index() {
            ScanIndex current = index;
            if (current != null) {
                return current;
            }
            synchronized (indexLock) {
                if (index != null) {
                    return index;
                }
                List<FileModel> files = new ArrayList<>();
                List<Route> routes = new ArrayList<>();
                try {
                    List<Path> targets = new ArrayList<>();
                    Files.walkFileTree(ws.root, new SimpleFileVisitor<>() {
                        @Override
                        public FileVisitResult preVisitDirectory(Path dir, BasicFileAttributes attrs) {
                            String name = dir.getFileName() == null ? "" : dir.getFileName().toString();
                            if (!dir.equals(ws.root) && (name.equals("target") || name.equals("build")
                                    || name.equals(".git") || name.equals("node_modules")
                                    || name.equals(".tokensafe") || name.equals(".gradle")
                                    || name.equals(".idea") || name.equals("out"))) {
                                return FileVisitResult.SKIP_SUBTREE;
                            }
                            return FileVisitResult.CONTINUE;
                        }

                        @Override
                        public FileVisitResult visitFile(Path file, BasicFileAttributes attrs) {
                            if (!attrs.isRegularFile()) {
                                return FileVisitResult.CONTINUE;
                            }
                            String name = file.getFileName().toString();
                            if (name.endsWith(".java")) {
                                targets.add(file);
                            }
                            return FileVisitResult.CONTINUE;
                        }
                    });
                    targets.sort((a, b) -> ws.relative(a).compareTo(ws.relative(b)));
                    for (Path file : targets) {
                        try {
                            String text = new String(Files.readAllBytes(file), StandardCharsets.UTF_8);
                            FileModel fm = new FileModel(ws.relative(file), file, text);
                            scanBody(fm, 0, fm.text.length(), 0, null);
                            files.add(fm);
                            routes.addAll(routesForFile(fm));
                        } catch (IOException ignored) {
                            // an unreadable source file must not fail the whole surface
                        }
                    }
                    routes.sort((a, b) -> {
                        int byPath = a.path.compareTo(b.path);
                        return byPath != 0 ? byPath : a.method.compareTo(b.method);
                    });
                } catch (IOException err) {
                    System.err.println("[oumv-java-spring] scan error: " + err.getMessage());
                }
                index = new ScanIndex(Collections.unmodifiableList(routes), Collections.unmodifiableList(files));
                return index;
            }
        }

        Object scanDump() {
            ScanIndex idx = index();
            List<Object> routeMaps = new ArrayList<>();
            for (Route route : idx.routes) {
                routeMaps.add(route.toMap());
            }
            List<Object> controllers = new ArrayList<>();
            for (FileModel fm : idx.files) {
                for (Member type : fm.types) {
                    if (hasAnn(type.anns, "RestController", "Controller")) {
                        controllers.add(map("class", type.name, "file", fm.rel, "startLine", type.startLine,
                                "endLine", type.endLine));
                    }
                }
            }
            return map(
                    "root", ws.root.toString(),
                    "framework", FRAMEWORK,
                    "routeCount", idx.routes.size(),
                    "routes", routeMaps,
                    "controllers", controllers,
                    "javaFiles", idx.files.size());
        }

        // ---- helpers

        void noteInternalError() {
            long now = System.currentTimeMillis();
            synchronized (internalErrors) {
                internalErrors.addLast(now);
                while (!internalErrors.isEmpty() && now - internalErrors.peekFirst() > 60_000L) {
                    internalErrors.pollFirst();
                }
            }
        }

        int errorCount1m() {
            long now = System.currentTimeMillis();
            synchronized (internalErrors) {
                while (!internalErrors.isEmpty() && now - internalErrors.peekFirst() > 60_000L) {
                    internalErrors.pollFirst();
                }
                return internalErrors.size();
            }
        }

        // ---- §4.1 result versioning (wire 1.6.0)

        /**
         * Digest of the workspace bytes (path + size + mtime, sorted), so a caller can
         * pass `ifVersion` and learn that its cached copy is still fresh.
         */
        String workspaceVersion() throws RpcException {
            StringBuilder sb = new StringBuilder();
            try {
                List<Path> files = new ArrayList<>();
                Files.walkFileTree(ws.root, new SimpleFileVisitor<>() {
                    @Override
                    public FileVisitResult preVisitDirectory(Path dir, BasicFileAttributes attrs) {
                        String name = dir.getFileName() == null ? "" : dir.getFileName().toString();
                        if (!dir.equals(ws.root) && (name.equals("target") || name.equals("build")
                                || name.equals(".git") || name.equals("node_modules")
                                || name.equals(".tokensafe") || name.equals(".gradle")
                                || name.equals(".idea") || name.equals("out"))) {
                            return FileVisitResult.SKIP_SUBTREE;
                        }
                        return FileVisitResult.CONTINUE;
                    }

                    @Override
                    public FileVisitResult visitFile(Path file, BasicFileAttributes attrs) {
                        if (attrs.isRegularFile()) {
                            files.add(file);
                        }
                        return FileVisitResult.CONTINUE;
                    }
                });
                files.sort(Comparator.comparing(path -> ws.root.relativize(path).toString()));
                for (Path file : files) {
                    sb.append(ws.root.relativize(file).toString().replace('\\', '/')).append('\0')
                            .append(Files.size(file)).append('\0')
                            .append(Files.getLastModifiedTime(file).toMillis()).append('\n');
                }
            } catch (IOException err) {
                throw RpcException.internal("cannot digest the workspace: " + err.getMessage());
            }
            return sha256(sb.toString().getBytes(StandardCharsets.UTF_8));
        }

        /**
         * §4.1: every result that carries a workspace version also honours `ifVersion`.
         * A match answers the short `{unchanged, workspaceVersion}` envelope; a stale
         * token answers -32010 with the current digest.
         */
        Map<String, Object> versioned(Map<String, Object> result, Map<String, Object> params) throws RpcException {
            String current = workspaceVersion();
            String ifVersion = str(params, "ifVersion");
            if (!blank(ifVersion)) {
                if (!ifVersion.equals(current)) {
                    throw new RpcException(-32010, "STALE_RESOURCE_VERSION: the workspace changed since " + ifVersion,
                            map("reason", "stale_version", "current", current));
                }
                return map("unchanged", true, "workspaceVersion", current);
            }
            result.put("workspaceVersion", current);
            return result;
        }

        void requireSession(Map<String, Object> params) throws RpcException {
            String sessionId = str(params, "sessionId");
            String binding = Sessions.fingerprint(opts.token);
            // Wire 1.11.0: a runtime that meters calls requires a session; a
            // stateless caller cannot be budgeted or deduplicated.
            if (blank(sessionId)) {
                throw RpcException.validation("session_required",
                        "sessionId is required by a runtime that meters calls; run oumv/handshake first",
                        map());
            }
            if (!sessions.validate(sessionId, binding)) {
                throw RpcException.validation("session_expired",
                        "unknown or expired sessionId " + sessionId + "; re-run oumv/handshake",
                        map("sessionId", sessionId));
            }
            // §3.2 (wire 1.8.0): the budget is charged after session validation (an
            // expired session is -32011, never -32012) and before dispatch, so a
            // refused call never takes effect.
            if (!blank(sessionId)) {
                long retryAfterMs = sessions.consume(sessionId, binding);
                if (retryAfterMs >= 0) {
                    throw RpcException.rateLimited(
                            "per-session request limit exhausted; retry after " + retryAfterMs + "ms",
                            map("reason", "rate_limited", "retryAfterMs", retryAfterMs));
                }
            }
        }

        // ---- handshake

        Map<String, Object> handshake(Map<String, Object> params) throws RpcException {
            String clientVersion = str(params, "protocolVersion");
            if (!blank(clientVersion)) {
                int[] parsed = parseProtocolVersion(clientVersion);
                if (parsed == null || parsed[0] != SUPPORTED_MAJOR || parsed[1] > SUPPORTED_MINOR_MAX) {
                    throw RpcException.unsupported("unsupported_protocol_version",
                            "protocol version " + clientVersion + " (this runtime serves " + PROTOCOL_VERSION + ")");
                }
            }
            List<String> levels = new ArrayList<>(Arrays.asList(observeLevels()));
            Object requested = params.get("requestedCapabilities");
            if (requested instanceof Map) {
                Object observe = ((Map<?, ?>) requested).get("observe");
                if (observe instanceof Map) {
                    Object wanted = ((Map<?, ?>) observe).get("levels");
                    if (wanted instanceof List && !((List<?>) wanted).isEmpty()) {
                        List<String> narrowed = new ArrayList<>();
                        for (Object level : (List<?>) wanted) {
                            if (level instanceof String && levels.contains(level)) {
                                narrowed.add((String) level);
                            }
                        }
                        levels = narrowed;
                    }
                }
            }
            long requestedTtl = Sessions.clampTtl(intParam(params, "sessionTtlSeconds", 0));
            long requestedRateLimit = intParam(params, "rateLimitRequests", 0);
            String sessionId = sessions.create(requestedTtl, requestedRateLimit, Sessions.fingerprint(opts.token));
            Map<String, Object> sessionsCap = map("ttlSeconds", true, "cancel", true,
                    "idempotency", !opts.readOnly ? true : null, "rateLimit", true);
            Map<String, Object> capabilities = map(
                    "observe", map("levels", levels, "formats", list("json")),
                    // Causality is advertised only when a real dispatch can be observed:
                    // with --app-url the verify probe feeds the trace ring.
                    "understand", map("causality", opts.appUrl != null, "impactAnalysis", true),
                    "index", map("symbols", true),
                    // §14.2: read-only data access exists only when --db wires a database.
                    // The capability describes what the code can do; a workspace policy
                    // (--no-query) keeps it advertised and refuses every call instead.
                    "observeQuery", map("readOnly", !blank(opts.dbUrl)),
                    // Wire 1.8.0: the per-session request budget is negotiated at handshake.
                    "sessions", sessionsCap,
                    "transports", list(opts.stdio ? "stdio" : "http"));
            if (opts.readOnly) {
                // §8.5: no writing pillar is advertised because none is registered, and
                // `sessions.idempotency` describes applyEdit/previewEdit replay — it goes too.
                capabilities.put("readOnly", true);
                sessionsCap.remove("idempotency");
            } else {
                capabilities.put("mutate", map("occ", true, "syntaxGuard", true, "multiFile", true,
                        "preview", true, "inlineVerify", true));
                // Advertise the rollback only when the host mounted the filter:
                // claiming it without one made sandbox verify look supported while
                // the application actually committed the probe.
                capabilities.put("verify", map("multiMetric", true, "build", true,
                        "sandboxRollback", opts.sandboxRollback, "sandboxEphemeral", opts.sandboxEphemeral));
            }
            return map(
                    "protocolVersion", PROTOCOL_VERSION,
                    "negotiatedVersion", blank(clientVersion) ? PROTOCOL_VERSION : clientVersion,
                    "profile", PROFILE,
                    "sessionId", sessionId,
                    "ttlSeconds", requestedTtl,
                    "rateLimit", map("requests", Sessions.clampRateLimit(requestedRateLimit),
                            "windowSeconds", Sessions.DEFAULT_RATE_WINDOW_SECONDS),
                    "runtimeInfo", map("name", NAME, "version", VERSION, "framework", FRAMEWORK,
                            "workspaceRoot", ws.root.toString()),
                    "capabilities", capabilities);
        }

        Map<String, Object> disconnect(Map<String, Object> params) throws RpcException {
            String sessionId = str(params, "sessionId");
            if (blank(sessionId)) {
                throw RpcException.validation("session_required",
                        "sessionId is required for oumv/disconnect", map("sessionId", ""));
            }
            boolean existed = sessions.delete(sessionId);
            if (!existed) {
                throw RpcException.validation("session_expired",
                        "unknown or expired sessionId " + sessionId, map("sessionId", sessionId));
            }
            return map("disconnected", true, "sessionId", sessionId);
        }

        static int[] parseProtocolVersion(String raw) {
            String[] parts = raw.trim().split("\\.");
            if (parts.length < 2) {
                return null;
            }
            try {
                return new int[] { Integer.parseInt(parts[0]), Integer.parseInt(parts[1]) };
            } catch (NumberFormatException err) {
                return null;
            }
        }

        // ---- observe

        Map<String, Object> observe(Map<String, Object> params) throws RpcException {
            String level = str(params, "level", "L0").trim().toUpperCase(Locale.ROOT);
            if (!Arrays.asList(observeLevels()).contains(level)) {
                if (level.equals("L4")) {
                    throw RpcException.unsupported("level_not_implemented",
                            "observe L4 needs a live request: start the sidecar with --app-url so oumv/verify "
                                    + "dispatches endpoint targets to the running Spring application, or attach a "
                                    + "trace-capable adapter to the application. No trace is ever fabricated.");
                }
                throw RpcException.unsupported("unsupported_level", "observe level " + level);
            }
            switch (level) {
                case "L0":
                    return versioned(observeL0(), params);
                case "L1":
                    return versioned(observeL1(params), params);
                case "L2":
                    return versioned(observeL2(params), params);
                case "L3":
                    return versioned(observeL3(params), params);
                case "L4":
                    return versioned(observeL4(params), params);
                default:
                    throw RpcException.unsupported("unsupported_level", "observe level " + level);
            }
        }

        /**
         * §4.1 L4: the recorded request executions. The ring only ever holds real
         * dispatches made by oumv/verify against {@code --app-url}; with no app URL
         * the level is not advertised and this method is unreachable.
         */
        Map<String, Object> observeL4(Map<String, Object> params) {
            String target = str(params, "target");
            String[] endpoint = blank(target) ? null : endpointOf(target);
            String wantedMethod = endpoint == null || endpoint[0].isEmpty() ? null : endpoint[0];
            String wantedPath = endpoint == null ? null : endpoint[1];
            List<Object> page = new ArrayList<>();
            for (RequestTrace trace : traceSnapshot()) {
                if (wantedPath != null) {
                    boolean methodOk = wantedMethod == null || trace.method.equalsIgnoreCase(wantedMethod);
                    boolean pathOk = trace.path.equals(wantedPath) || templateMatches(trace.route, wantedPath);
                    if (!methodOk || !pathOk) {
                        continue;
                    }
                } else if (!blank(target) && !trace.handler.equals(target.trim())) {
                    continue;
                }
                page.add(trace.toMap());
            }
            Map<String, Object> data = map("traces", page, "traceCount", page.size());
            if (!blank(target)) {
                data.put("target", target);
            }
            if (page.isEmpty()) {
                data.put("note", "no request has been observed yet: oumv/verify an endpoint target "
                        + "with --app-url configured, then read L4 again");
            }
            return envelope("L4", data, null);
        }

        Map<String, Object> observeL0() {
            int errors = errorCount1m();
            String status = errors > 0 ? "DEGRADED" : "HEALTHY";
            Map<String, Object> data = map(
                    "status", status,
                    "uptimeSeconds", Math.max(0, Instant.now().getEpochSecond() - startedAt.getEpochSecond()),
                    "activeRoutes", index().routes.size(),
                    "errorCount1m", errors,
                    "framework", FRAMEWORK);
            return envelope("L0", data, null);
        }

        Map<String, Object> observeL1(Map<String, Object> params) {
            List<Route> routes = index().routes;
            int limit = intParam(params, "limit", 0);
            int start = 0;
            String cursor = str(params, "cursor");
            if (!blank(cursor)) {
                try {
                    start = Math.max(0, Integer.parseInt(cursor.trim()));
                } catch (NumberFormatException ignored) {
                    start = 0;
                }
            }
            if (start > routes.size()) {
                start = routes.size();
            }
            int end = routes.size();
            boolean hasMore = false;
            String nextCursor = null;
            if (limit > 0 && start + limit < routes.size()) {
                end = start + limit;
                hasMore = true;
                nextCursor = Integer.toString(end);
            }
            List<Object> page = new ArrayList<>();
            for (Route route : routes.subList(start, end)) {
                page.add(route.toMap());
            }
            Map<String, Object> data = map(
                    "routes", page,
                    // spec §4.1 names the collection `endpoints` for the backend
                    // profile; both keys carry the identical array (unknown fields
                    // are ignored by conforming clients).
                    "endpoints", page,
                    "total", routes.size());
            if (limit > 0) {
                data.put("hasMore", hasMore);
                if (nextCursor != null) {
                    data.put("nextCursor", nextCursor);
                }
            }
            if (routes.isEmpty()) {
                data.put("note", "no @RestController/@Controller handler routes found under "
                        + ws.root + " (scanned " + index().files.size() + " .java files)");
            }
            return envelope("L1", data, null);
        }

        Map<String, Object> observeL2(Map<String, Object> params) throws RpcException {
            String target = str(params, "target");
            if (blank(target)) {
                throw RpcException.invalidParams("target_required", "target is required for observe L2");
            }
            Route route = findRoute(target);
            if (route != null) {
                FileModel fm = fileFor(route.rel);
                Member method = null;
                if (fm != null) {
                    for (Member candidate : fm.methods) {
                        if (candidate.symbol().equals(route.handler)) {
                            method = candidate;
                            break;
                        }
                    }
                }
                Map<String, Object> data = map(
                        "target", target,
                        "kind", "endpoint",
                        "method", route.method,
                        "path", route.path,
                        "handler", route.handler,
                        "handlerName", route.handler,
                        "file", route.rel,
                        "startLine", route.startLine,
                        "endLine", route.endLine,
                        "note", "contract derived statically from Spring annotations in " + route.rel
                                + "; no live ApplicationContext exists in this sidecar, so no DTO reflection is claimed");
                if (method != null) {
                    List<Map<String, Object>> paramsList = parseParams(fm, method);
                    if (!paramsList.isEmpty()) {
                        data.put("params", new ArrayList<Object>(paramsList));
                    }
                    String declaredReturn = declaredReturnType(fm, method);
                    if (!blank(declaredReturn)) {
                        data.put("responseType", declaredReturn);
                        List<Object> responses = new ArrayList<>();
                        responses.add(map("declaredType", declaredReturn,
                                "note", "declared Java return type; no HTTP status mapping is inferred "
                                        + "without a live Spring context"));
                        data.put("responses", responses);
                    }
                }
                data.put("evidence", map("provenance", "static", "sourceAdapter", NAME, "confidence", "probable"));
                return envelope("L2", data, evidenceStatic());
            }
            FileModel model = findType(target);
            if (model != null) {
                Member type = null;
                String simple = simpleName(target);
                for (Member candidate : model.types) {
                    if (candidate.name.equals(simple)) {
                        type = candidate;
                        break;
                    }
                }
                if (type != null) {
                    List<Object> fields = new ArrayList<>();
                    for (FieldInfo field : model.fields) {
                        if (type.name.equals(field.owner)) {
                            fields.add(map("name", field.name, "type", field.type));
                        }
                    }
                    Map<String, Object> data = map(
                            "target", target,
                            "kind", "model",
                            "model", type.name,
                            "file", model.rel,
                            "startLine", type.startLine,
                            "endLine", type.endLine,
                            "fields", fields,
                            "note", "model shape derived statically from the declaration; annotations are not resolved "
                                    + "to a schema (no Spring context and no reflection on the classpath)");
                    data.put("evidence", map("provenance", "static", "sourceAdapter", NAME, "confidence", "probable"));
                    return envelope("L2", data, evidenceStatic());
                }
            }
            throw RpcException.resourceNotFound("target_not_found",
                    "no Spring route or model under " + ws.root + " matches target " + target);
        }

        Map<String, Object> observeL3(Map<String, Object> params) throws RpcException {
            String target = str(params, "target");
            if (blank(target)) {
                throw RpcException.invalidParams("target_required", "target is required for observe L3");
            }
            if (!target.contains("#") && endpointOf(target) != null) {
                Route route = findRoute(target);
                if (route == null) {
                    throw RpcException.resourceNotFound("target_not_found",
                            "no Spring route matches target " + target);
                }
                Path file = ws.root.resolve(route.rel);
                if (!Files.isRegularFile(file)) {
                    throw RpcException.resourceNotFound("file_not_found",
                            "route " + route.handler + " points at a missing file " + route.rel);
                }
                byte[] bytes;
                try {
                    bytes = Files.readAllBytes(file);
                } catch (IOException err) {
                    throw RpcException.resourceNotFound("file_not_found", "cannot read " + route.rel);
                }
                String text = new String(bytes, StandardCharsets.UTF_8);
                SourceText source = new SourceText(text);
                Map<String, Object> data = map(
                        "symbol", route.handler,
                        "path", route.rel,
                        "source", source.slice(route.startLine, route.endLine),
                        "version", sha256(bytes),
                        "startLine", route.startLine,
                        "endLine", route.endLine);
                return envelope("L3", data,
                        map("provenance", "static", "sourceAdapter", NAME, "confidence", "confirmed"));
            }
            String path = target;
            String symbol = null;
            int hash = target.lastIndexOf('#');
            if (hash > 0 && hash < target.length() - 1 && !target.substring(hash + 1).contains("/")) {
                path = target.substring(0, hash);
                symbol = target.substring(hash + 1);
            }
            Map<String, Object> sourceResult = getSource(map("path", path, "symbol", symbol));
            Map<String, Object> data = map(
                    "symbol", sourceResult.getOrDefault("symbol", symbol == null ? "" : symbol),
                    "path", sourceResult.get("path"),
                    "source", sourceResult.get("source"),
                    "version", sourceResult.get("version"),
                    "startLine", sourceResult.get("startLine"),
                    "endLine", sourceResult.get("endLine"));
            return envelope("L3", data,
                    map("provenance", "static", "sourceAdapter", NAME, "confidence", "confirmed"));
        }

        static Map<String, Object> envelope(String level, Map<String, Object> data, Map<String, Object> evidence) {
            Map<String, Object> result = map("level", level, "format", "json", "data", data);
            if (evidence != null) {
                result.put("evidence", evidence);
            }
            return result;
        }

        static Map<String, Object> evidenceStatic() {
            return map("provenance", "static", "sourceAdapter", NAME, "confidence", "probable");
        }

        String declaredReturnType(FileModel fm, Member method) {
            String head = fm.text.substring(method.declStart, method.parenOpen).trim();
            int nameStart = head.length();
            while (nameStart > 0 && Character.isJavaIdentifierPart(head.charAt(nameStart - 1))) {
                nameStart--;
            }
            String type = head.substring(0, nameStart).trim();
            type = type.replaceAll("^(public|protected|private|static|final|synchronized|abstract|default)\\s+", "");
            return type;
        }

        FileModel fileFor(String rel) {
            for (FileModel fm : index().files) {
                if (fm.rel.equals(rel)) {
                    return fm;
                }
            }
            return null;
        }

        FileModel findType(String target) {
            String simple = simpleName(target);
            for (FileModel fm : index().files) {
                for (Member type : fm.types) {
                    if (type.name.equals(simple)) {
                        return fm;
                    }
                }
            }
            return null;
        }

        static String simpleName(String target) {
            String s = target.trim();
            int hash = s.indexOf('#');
            if (hash > 0) {
                s = s.substring(0, hash);
            }
            int dot = s.lastIndexOf('.');
            if (dot >= 0) {
                s = s.substring(dot + 1);
            }
            return s;
        }

        // ---- route matching

        static String[] endpointOf(String target) {
            String t = target == null ? "" : target.trim();
            if (t.isEmpty()) {
                return null;
            }
            if (t.startsWith("/")) {
                return new String[] { "", t };
            }
            int space = t.indexOf(' ');
            if (space > 0) {
                String method = t.substring(0, space).trim().toUpperCase(Locale.ROOT);
                String path = t.substring(space + 1).trim();
                if (path.startsWith("/") && method.matches("[A-Z]+")) {
                    return new String[] { method, path };
                }
            }
            return null;
        }

        Route findRoute(String target) {
            String[] endpoint = endpointOf(target);
            String method = null;
            String path = null;
            if (endpoint != null) {
                method = endpoint[0].isEmpty() ? null : endpoint[0];
                path = endpoint[1];
            }
            Route bySymbol = null;
            for (Route route : index().routes) {
                if (route.handler.equals(target.trim())) {
                    return route;
                }
            }
            for (Route route : index().routes) {
                if (path == null) {
                    continue;
                }
                boolean methodOk = method == null || route.method.equalsIgnoreCase(method) || route.method.equals("ANY");
                if (!methodOk) {
                    continue;
                }
                if (route.path.equals(path)) {
                    return route;
                }
                if (bySymbol == null && templateMatches(route.path, path)) {
                    bySymbol = route;
                }
            }
            return bySymbol;
        }

        static boolean templateMatches(String pattern, String concrete) {
            String[] left = pattern.split("/", -1);
            String[] right = concrete.split("/", -1);
            if (left.length != right.length) {
                return false;
            }
            for (int i = 0; i < left.length; i++) {
                String segment = left[i];
                if (segment.equals(right[i])) {
                    continue;
                }
                if (segment.startsWith("{") && segment.endsWith("}") && !right[i].isEmpty()) {
                    continue;
                }
                return false;
            }
            return true;
        }

        // ---- getSource

        Map<String, Object> getSource(Map<String, Object> params) throws RpcException {
            String requestedPath = firstNonBlank(str(params, "path"), str(params, "filePath"));
            Path file = ws.resolve(requestedPath);
            if (!Files.isRegularFile(file)) {
                throw RpcException.resourceNotFound("file_not_found", "file does not exist: " + requestedPath);
            }
            byte[] bytes;
            try {
                bytes = Files.readAllBytes(file);
            } catch (IOException err) {
                throw RpcException.resourceNotFound("file_not_found", "cannot read " + requestedPath);
            }
            String version = sha256(bytes);
            String symbol = str(params, "symbol");
            String ifVersion = str(params, "ifVersion");
            if (!blank(ifVersion) && ifVersion.equals(version)) {
                Map<String, Object> result = map("path", requestedPath, "version", version, "unchanged", true);
                if (!blank(symbol)) {
                    result.put("symbol", symbol);
                }
                return result;
            }
            String text = new String(bytes, StandardCharsets.UTF_8);
            SourceText source = new SourceText(text);
            int startLine = 1;
            int endLine = source.lineCount();
            if (!blank(symbol)) {
                FileModel fm = new FileModel(ws.relative(file), file, text);
                scanBody(fm, 0, text.length(), 0, null);
                Member member = resolveSymbol(fm, symbol);
                if (member == null) {
                    throw RpcException.resourceNotFound("symbol_not_found",
                            "symbol " + symbol + " does not exist in " + requestedPath);
                }
                startLine = member.startLine;
                endLine = member.endLine;
            }
            int requestedStart = intParam(params, "startLine", 0);
            int requestedEnd = intParam(params, "endLine", 0);
            if (requestedStart > 0) {
                startLine = requestedStart;
            }
            if (requestedEnd > 0) {
                endLine = requestedEnd;
            }
            if (startLine < 1) {
                startLine = 1;
            }
            if (startLine > source.lineCount()) {
                startLine = source.lineCount();
            }
            if (endLine > source.lineCount()) {
                endLine = source.lineCount();
            }
            if (endLine < startLine) {
                endLine = startLine;
            }
            Map<String, Object> result = map(
                    "path", requestedPath,
                    "source", source.slice(startLine, endLine),
                    "version", version,
                    "startLine", startLine,
                    "endLine", endLine);
            if (!blank(symbol)) {
                result.put("symbol", symbol);
            }
            return result;
        }

        // ---- applyEdit

        static final Set<String> MODES = new LinkedHashSet<>(
                Arrays.asList("replace", "create", "symbol", "delete", "rename", "patch"));

        /**
         * §4.3: `mode` is mandatory whenever `symbol`, `hunks` or `renameTo` is present.
         * Without it the request defaults to replace, which ignores the field and writes
         * `replacement` as the WHOLE file — a symbol edit used to truncate the target.
         */
        static void requireModeForScopedFields(Map<?, ?> item) throws RpcException {
            String rawMode = item.get("mode") instanceof String ? ((String) item.get("mode")).trim() : "";
            if (!rawMode.isEmpty() && !"replace".equalsIgnoreCase(rawMode)) {
                return;
            }
            Object symbol = item.get("symbol");
            if (symbol instanceof String && !((String) symbol).trim().isEmpty()) {
                throw RpcException.invalidParams("mode_required_with_symbol",
                        "mode is required when symbol is present; send mode='symbol' "
                                + "(replace would ignore it and overwrite the whole file)");
            }
            Object hunks = item.get("hunks");
            if (hunks instanceof List && !((List<?>) hunks).isEmpty()) {
                throw RpcException.invalidParams("mode_required_with_hunks",
                        "mode is required when hunks is present; send mode='patch' "
                                + "(replace would ignore it and overwrite the whole file)");
            }
            Object renameTo = item.get("renameTo");
            if (renameTo instanceof String && !((String) renameTo).trim().isEmpty()) {
                throw RpcException.invalidParams("mode_required_with_rename_to",
                        "mode is required when renameTo is present; send mode='rename' "
                                + "(replace would ignore it and overwrite the whole file)");
            }
        }

        Map<String, Object> applyEdit(Map<String, Object> params) throws RpcException {
            // Wire 1.7.0: `verify` is the same object as oumv/verify. It is decoded
            // before any byte is written (a malformed one is a request error, never a
            // half-applied edit) and runs after the edit, outside the mutation lock.
            Object verifyRaw = params.get("verify");
            if (verifyRaw != null && !(verifyRaw instanceof Map)) {
                throw RpcException.invalidParams("verify_invalid", "verify must be an object");
            }
            // Wire 1.5.0: a request carrying `edits` is a multi-file atomic batch.
            Object batchRaw = params.get("edits");
            if (batchRaw instanceof List && !((List<?>) batchRaw).isEmpty()) {
                // Wire 1.7.0: verify needs one unambiguous edited file. A batch that
                // also asks for a verdict is refused before any write instead of
                // silently skipping it — a client must never believe a probe ran when
                // it did not.
                if (verifyRaw != null) {
                    throw RpcException.validation("verify_not_batchable",
                            "verify is not supported on an applyEdit batch; send a single edit or call verify separately",
                            null);
                }
                return applyEditBatch(params, (List<?>) batchRaw);
            }
            String requestedPath = firstNonBlank(str(params, "path"), str(params, "filePath"));
            String mode = str(params, "mode", "replace").trim().toLowerCase(Locale.ROOT);
            if (mode.isEmpty()) {
                mode = "replace";
            }
            requireModeForScopedFields(params);
            String replacement = firstNonBlank(str(params, "replacement"), str(params, "source"));
            String expectedVersion = str(params, "expectedVersion");
            Map<String, Object> result;
            synchronized (mutateLock) {
                Path file = ws.resolve(requestedPath); // guard 1: boundary (-32003)
                if (!MODES.contains(mode)) {
                    throw RpcException.unsupported("unknown_mode",
                            "unknown applyEdit mode " + mode + " (supported: replace, create, symbol, delete, rename, patch)");
                }
                List<Path> lockTargets = new ArrayList<>();
                lockTargets.add(file);
                if ("rename".equals(mode)) {
                    String renameTo = str(params, "renameTo");
                    if (renameTo != null && !renameTo.isBlank()) {
                        try {
                            Path dest = ws.resolve(renameTo);
                            if (!dest.equals(file)) {
                                lockTargets.add(dest);
                            }
                        } catch (RpcException ignored) {
                            // renameFile will report the exact error
                        }
                    }
                }
                List<AutoCloseable> locks = acquireCanonicalLocks(lockTargets);
                try {
                    switch (mode) {
                        case "create":
                            result = createFile(requestedPath, file, replacement, expectedVersion);
                            break;
                        case "patch":
                            result = patchFile(params, requestedPath, file, replacement, expectedVersion);
                            break;
                        case "delete":
                            result = deleteFile(requestedPath, file, replacement, expectedVersion);
                            break;
                        case "rename":
                            result = renameFile(params, requestedPath, file, replacement, expectedVersion);
                            break;
                        case "symbol":
                            result = symbolReplace(requestedPath, file, replacement, expectedVersion, str(params, "symbol"));
                            break;
                        default:
                            result = replaceFile(requestedPath, file, replacement, expectedVersion, str(params, "symbol"));
                            break;
                    }
                } finally {
                    releaseLocks(locks);
                }
            }
            return applyInlineVerify(params, result);
        }

        /**
         * Wire 1.7.0: run `applyEdit.verify` in-process after a successful single-file
         * edit. The edit is already written and is never rolled back because the probe
         * failed or could not run: the verdict (`verify`) or the dispatch error
         * (`verifyError`) is reported beside it. Batch requests never verify.
         */
        Map<String, Object> applyInlineVerify(Map<String, Object> params, Map<String, Object> result)
                throws RpcException {
            if (result == null || !"APPLIED".equals(result.get("status"))) {
                return result;
            }
            Object raw = params.get("verify");
            if (!(raw instanceof Map)) {
                return result;
            }
            try {
                result.put("verify", verify(castMap(raw)));
            } catch (RpcException err) {
                result.put("verifyError", errorObject(err.code, err.getMessage(), err.data));
            }
            return result;
        }

        /** The wire shape of an error object, reused for the inline `verifyError`. */
        static Map<String, Object> errorObject(int code, String message, Map<String, Object> data) {
            Map<String, Object> error = map("code", code, "message", message);
            if (data != null) {
                error.put("data", data);
            }
            return error;
        }

        /** §3 idempotency: a retry carrying the same key replays the first final result. */
        Map<String, Object> applyEditIdempotent(Map<String, Object> params) throws RpcException {
            return withIdempotency(params, true);
        }

        Map<String, Object> previewEditIdempotent(Map<String, Object> params) throws RpcException {
            return withIdempotency(params, false);
        }

        private Map<String, Object> withIdempotency(Map<String, Object> params, boolean apply) throws RpcException {
            String key = str(params, "idempotencyKey", "").trim();
            if (blank(key)) {
                return apply ? applyEdit(params) : previewEdit(params);
            }
            String cacheKey = firstNonBlank(str(params, "sessionId", "default"), "default") + ":" + key;
            String paramsHash = canonicalParamsHash(apply ? "oumv/applyEdit" : "oumv/previewEdit", params);
            CompletableFuture<Void> done = new CompletableFuture<>();
            for (CompletableFuture<Void> running; (running = keyedRequests.putIfAbsent(cacheKey, done)) != null; ) {
                running.join();
            }
            try {
                return replayOrRun(cacheKey, key, paramsHash, params, apply);
            } finally {
                keyedRequests.remove(cacheKey, done);
                done.complete(null);
            }
        }

        private Map<String, Object> replayOrRun(String cacheKey, String key, String paramsHash,
                Map<String, Object> params, boolean apply) throws RpcException {
            IdempotencyEntry cached = idempotency.get(cacheKey);
            if (cached != null) {
                if (System.currentTimeMillis() - cached.storedAtMillis > IDEMPOTENCY_TTL_MILLIS) {
                    idempotency.remove(cacheKey);
                } else {
                    // A reused key with different params is -32001, never a replay.
                    if (!cached.paramsHash.equals(paramsHash)) {
                        throw RpcException.conflict("idempotency_key_reused",
                                "idempotencyKey " + key + " was already used for a different request",
                                Collections.emptyMap());
                    }
                    return new LinkedHashMap<>(cached.result);
                }
            }
            Map<String, Object> result = apply ? applyEdit(params) : previewEdit(params);
            pruneIdempotency();
            idempotency.put(cacheKey, new IdempotencyEntry(paramsHash, result, System.currentTimeMillis()));
            return result;
        }

        /** Drops expired entries, then evicts oldest-first down to the cap. */
        private void pruneIdempotency() {
            long now = System.currentTimeMillis();
            for (Map.Entry<String, IdempotencyEntry> entry : idempotency.entrySet()) {
                if (now - entry.getValue().storedAtMillis > IDEMPOTENCY_TTL_MILLIS) {
                    idempotency.remove(entry.getKey());
                }
            }
            if (idempotency.size() <= IDEMPOTENCY_LIMIT) {
                return;
            }
            List<String> oldestFirst = new ArrayList<>(idempotency.keySet());
            oldestFirst.sort(Comparator.comparingLong(name -> idempotency.get(name).storedAtMillis));
            for (int index = 0; index < oldestFirst.size() - IDEMPOTENCY_LIMIT; index++) {
                idempotency.remove(oldestFirst.get(index));
            }
        }

        /** §3: SHA-256 of method plus canonical params, minus retry-variable envelope fields. */
        static String canonicalParamsHash(String method, Map<String, Object> params) {
            Map<String, Object> canonical = new LinkedHashMap<>(params);
            canonical.remove("sessionId");
            canonical.remove("requestId");
            canonical.remove("timeoutMs");
            canonical.remove("idempotencyKey");
            return sha256((method + "\n" + canonicalJson(canonical)).getBytes(StandardCharsets.UTF_8));
        }

        /** Stable JSON: object keys sorted, so a retry with reordered fields hashes equally. */
        static String canonicalJson(Object value) {
            if (value instanceof Map<?, ?> map) {
                List<String> keys = new ArrayList<>();
                for (Object key : map.keySet()) {
                    keys.add(String.valueOf(key));
                }
                Collections.sort(keys);
                StringBuilder out = new StringBuilder("{");
                for (int index = 0; index < keys.size(); index++) {
                    if (index > 0) {
                        out.append(',');
                    }
                    String key = keys.get(index);
                    out.append(Json.stringify(key)).append(':').append(canonicalJson(map.get(key)));
                }
                return out.append('}').toString();
            }
            if (value instanceof List<?> list) {
                StringBuilder out = new StringBuilder("[");
                for (int index = 0; index < list.size(); index++) {
                    if (index > 0) {
                        out.append(',');
                    }
                    out.append(canonicalJson(list.get(index)));
                }
                return out.append(']').toString();
            }
            return Json.stringify(value);
        }

        // ---- batch (wire 1.5.0): every item staged before the first byte is written

        static final class StagedBatchEdit {
            final Path file;
            final String rel;
            final byte[] content;
            final byte[] previous;
            final boolean created;
            final int hunksApplied;

            StagedBatchEdit(Path file, String rel, byte[] content, byte[] previous, boolean created, int hunksApplied) {
                this.file = file;
                this.rel = rel;
                this.content = content;
                this.previous = previous;
                this.created = created;
                this.hunksApplied = hunksApplied;
            }
        }

        static RpcException annotateEdit(RpcException error, int index, String path) {
            Map<String, Object> data = new LinkedHashMap<>();
            if (error.data != null) {
                data.putAll(error.data);
            }
            data.put("editIndex", index);
            if (!blank(path)) {
                data.put("path", path);
            }
            return new RpcException(error.code, error.getMessage(), data);
        }

        Map<String, Object> applyEditBatch(Map<String, Object> params, List<?> items) throws RpcException {
            if (items.size() > MAX_BATCH_ITEMS) {
                throw RpcException.validation("batch_size",
                        "edits must hold 1.." + MAX_BATCH_ITEMS + " items",
                        map("count", items.size()));
            }
            synchronized (mutateLock) {
                List<StagedBatchEdit> staged = new ArrayList<>();
                Set<String> seen = new LinkedHashSet<>();
                for (int index = 0; index < items.size(); index++) {
                    Object raw = items.get(index);
                    String pathHint = raw instanceof Map && ((Map<?, ?>) raw).get("path") instanceof String
                            ? (String) ((Map<?, ?>) raw).get("path")
                            : "";
                    try {
                        if (!(raw instanceof Map)) {
                            throw RpcException.validation("item_invalid", "edit " + index + " is not an object",
                                    map("reason", "item_invalid"));
                        }
                        staged.add(stageBatchItem((Map<?, ?>) raw, seen));
                    } catch (RpcException error) {
                        throw annotateEdit(error, index, pathHint);
                    }
                }
                List<Path> batchLockTargets = new ArrayList<>();
                for (StagedBatchEdit edit : staged) {
                    batchLockTargets.add(edit.file);
                }
                List<AutoCloseable> batchLocks = acquireCanonicalLocks(batchLockTargets);
                List<StagedBatchEdit> written = new ArrayList<>();
                try {
                    for (StagedBatchEdit edit : staged) {
                        if (edit.created && edit.file.getParent() != null) {
                            Files.createDirectories(edit.file.getParent());
                        }
                        written.add(edit);
                        ws.atomicWrite(edit.file, edit.content);
                    }
                } catch (IOException err) {
                    List<String> failures = new ArrayList<>();
                    for (int i = written.size() - 1; i >= 0; i--) {
                        StagedBatchEdit done = written.get(i);
                        try {
                            if (done.created) {
                                Files.deleteIfExists(done.file);
                            } else {
                                ws.atomicWrite(done.file, done.previous);
                            }
                        } catch (IOException restoreErr) {
                            failures.add(done.rel + ": " + restoreErr.getMessage());
                        }
                    }
                    int failedAt = Math.min(written.size(), staged.size() - 1);
                    Map<String, Object> data = map(
                            "editIndex", failedAt,
                            "path", staged.get(failedAt).rel,
                            "rolledBack", failures.isEmpty());
                    if (!failures.isEmpty()) {
                        data.put("rollbackErrors", failures);
                    }
                    throw new RpcException(-32603, "failed to persist edit: " + err.getMessage(), data);
                } finally {
                    releaseLocks(batchLocks);
                }
                List<Object> results = new ArrayList<>();
                for (StagedBatchEdit edit : staged) {
                    Map<String, Object> item = map(
                            "path", edit.rel,
                            "newVersion", sha256(edit.content));
                    if (edit.created) {
                        item.put("created", true);
                    }
                    if (edit.hunksApplied > 0) {
                        item.put("hunksApplied", edit.hunksApplied);
                    }
                    results.add(item);
                }
                return map("status", "APPLIED", "edits", results);
            }
        }

        StagedBatchEdit stageBatchItem(Map<?, ?> item, Set<String> seen) throws RpcException {
            String path = item.get("path") instanceof String ? ((String) item.get("path")).trim() : "";
            if (blank(path)) {
                throw RpcException.validation("path_required", "path is required", map("reason", "path_required"));
            }
            Path file = ws.resolve(path);
            String rel = ws.relative(file);
            if (!seen.add(rel)) {
                throw RpcException.validation("duplicate_path",
                        "duplicate path in batch: " + rel, map("reason", "duplicate_path"));
            }
            String mode = item.get("mode") instanceof String
                    ? ((String) item.get("mode")).trim().toLowerCase(Locale.ROOT)
                    : "replace";
            if (mode.isEmpty()) {
                mode = "replace";
            }
            requireModeForScopedFields(item);
            if (!mode.equals("replace") && !mode.equals("create") && !mode.equals("patch")) {
                throw RpcException.unsupported("unknown_mode",
                        "applyEdit batch mode " + mode + " (only replace/create/patch are atomic)");
            }
            String replacement = item.get("replacement") instanceof String ? (String) item.get("replacement") : null;
            String expectedVersion = item.get("expectedVersion") instanceof String
                    ? ((String) item.get("expectedVersion")).trim()
                    : null;
            boolean exists = Files.isRegularFile(file);

            if (mode.equals("create")) {
                if (blank(replacement)) {
                    throw RpcException.validation("replacement_required",
                            "replacement is required for mode=create", map("reason", "replacement_required"));
                }
                if (!blank(expectedVersion)) {
                    throw RpcException.validation("create_forbids_version",
                            "VALIDATION_FAILED: expectedVersion must be omitted for mode=create",
                            map("reason", "create_forbids_version"));
                }
                if (exists) {
                    throw RpcException.conflict("file_exists",
                            "CONFLICT_DETECTED: file already exists; use mode=replace with its version",
                            map("reason", "file_exists"));
                }
                requireSyntax(replacement, rel);
                return new StagedBatchEdit(file, rel, replacement.getBytes(StandardCharsets.UTF_8), null, true, 0);
            }

            if (!exists) {
                throw RpcException.resourceNotFound("file_not_found", "file does not exist: " + rel);
            }
            byte[] currentBytes = readBytes(file, rel);
            String currentText = new String(currentBytes, StandardCharsets.UTF_8);
            String currentVersion = sha256(currentBytes);

            String content;
            int hunksApplied = 0;
            if (mode.equals("patch")) {
                Object rawHunks = item.get("hunks");
                List<?> hunks = rawHunks instanceof List ? (List<?>) rawHunks : Collections.emptyList();
                if (hunks.isEmpty()) {
                    throw RpcException.validation("hunks_required", "hunks is required for mode=patch",
                            map("reason", "hunks_required"));
                }
                content = currentText;
                for (int index = 0; index < hunks.size(); index++) {
                    Object rawHunk = hunks.get(index);
                    if (!(rawHunk instanceof Map)) {
                        throw RpcException.validation("hunk_invalid", "hunk " + index + " is not an object",
                                map("hunk", index));
                    }
                    Map<?, ?> hunk = (Map<?, ?>) rawHunk;
                    String target = hunk.get("target") instanceof String ? (String) hunk.get("target") : null;
                    String hunkReplacement = hunk.get("replacement") instanceof String
                            ? (String) hunk.get("replacement")
                            : "";
                    if (blank(target)) {
                        throw RpcException.validation("target_required", "hunk " + index + " has an empty target",
                                map("hunk", index));
                    }
                    content = applyHunk(content, index, target, hunkReplacement,
                            intOf(hunk.get("startLine")), intOf(hunk.get("endLine")),
                            Boolean.TRUE.equals(hunk.get("replaceAll")));
                }
                hunksApplied = hunks.size();
            } else {
                if (blank(replacement)) {
                    throw RpcException.validation("replacement_required",
                            "replacement is required for mode=replace", map("reason", "replacement_required"));
                }
                content = replacement;
            }
            // §4.3 guard order: syntax (step 3) before the expectedVersion rules (4-5).
            requireSyntax(content, rel);
            requireVersion(expectedVersion, currentVersion, rel);
            return new StagedBatchEdit(file, rel, content.getBytes(StandardCharsets.UTF_8), currentBytes, false, hunksApplied);
        }

        void requireSyntax(String content, String rel) throws RpcException {
            SyntaxResult syntax = javaSyntaxCheck(content);
            if (!syntax.status.equals("passed")) {
                throw RpcException.syntax("pre-flight syntax check failed for " + rel, syntax.error);
            }
        }

        // ---- previewEdit (wire 1.6.0, §4.4): the same guards, never a write

        Map<String, Object> previewEdit(Map<String, Object> params) throws RpcException {
            List<Object> previews = new ArrayList<>();
            Object rawBatch = params.get("edits");
            if (rawBatch instanceof List && !((List<?>) rawBatch).isEmpty()) {
                if (((List<?>) rawBatch).size() > MAX_BATCH_ITEMS) {
                    throw RpcException.validation("edits_size", "edits must hold 1.." + MAX_BATCH_ITEMS + " items",
                            map("reason", "edits_size"));
                }
                for (Object raw : (List<?>) rawBatch) {
                    if (!(raw instanceof Map)) {
                        throw RpcException.validation("item_invalid", "every edit must be an object",
                                map("reason", "item_invalid"));
                    }
                    previews.add(previewOne(castMap(raw)));
                }
            } else {
                previews.add(previewOne(params));
            }
            return map("status", "PREVIEW", "applied", false, "previews", previews, "files", previews.size());
        }

        Map<String, Object> previewOne(Map<String, Object> item) throws RpcException {
            String path = firstNonBlank(str(item, "path"), str(item, "filePath"));
            String mode = str(item, "mode", "replace").trim().toLowerCase(Locale.ROOT);
            if (mode.isEmpty()) {
                mode = "replace";
            }
            requireModeForScopedFields(item);
            String replacement = firstNonBlank(str(item, "replacement"), str(item, "source"));
            String expectedVersion = str(item, "expectedVersion");
            Path file = ws.resolve(path);
            boolean exists = Files.isRegularFile(file);
            String content;
            if (mode.equals("create")) {
                if (blank(replacement)) {
                    throw RpcException.validation("replacement_required",
                            "replacement is required for mode=create", map("reason", "replacement_required"));
                }
                if (!blank(expectedVersion)) {
                    throw RpcException.validation("create_forbids_version",
                            "VALIDATION_FAILED: expectedVersion must be omitted for mode=create",
                            map("reason", "create_forbids_version"));
                }
                if (exists) {
                    throw RpcException.conflict("file_exists",
                            "CONFLICT_DETECTED: file already exists; use mode=replace with its version",
                            map("reason", "file_exists"));
                }
                content = replacement;
            } else if (mode.equals("patch")) {
                if (!exists) {
                    throw RpcException.resourceNotFound("file_not_found", "file does not exist: " + path);
                }
                Object rawHunks = item.get("hunks");
                List<?> hunks = rawHunks instanceof List ? (List<?>) rawHunks : Collections.emptyList();
                if (hunks.isEmpty()) {
                    throw RpcException.validation("hunks_required", "hunks is required for mode=patch",
                            map("reason", "hunks_required"));
                }
                content = new String(readBytes(file, path), StandardCharsets.UTF_8);
                for (int index = 0; index < hunks.size(); index++) {
                    Object rawHunk = hunks.get(index);
                    if (!(rawHunk instanceof Map)) {
                        throw RpcException.validation("hunk_invalid", "hunk " + index + " is not an object",
                                map("hunk", index));
                    }
                    Map<?, ?> hunk = (Map<?, ?>) rawHunk;
                    String target = hunk.get("target") instanceof String ? (String) hunk.get("target") : null;
                    String hunkReplacement = hunk.get("replacement") instanceof String
                            ? (String) hunk.get("replacement")
                            : "";
                    if (blank(target)) {
                        throw RpcException.validation("target_required", "hunk " + index + " has an empty target",
                                map("hunk", index));
                    }
                    content = applyHunk(content, index, target, hunkReplacement,
                            intOf(hunk.get("startLine")), intOf(hunk.get("endLine")),
                            Boolean.TRUE.equals(hunk.get("replaceAll")));
                }
            } else if (mode.equals("delete") || mode.equals("rename")) {
                if (!exists) {
                    throw RpcException.resourceNotFound("file_not_found", "file does not exist: " + path);
                }
                content = null;
            } else if (mode.equals("replace") || mode.equals("symbol")) {
                if (!exists) {
                    throw RpcException.resourceNotFound("file_not_found", "file does not exist: " + path);
                }
                if (blank(replacement)) {
                    throw RpcException.validation("replacement_required",
                            "replacement is required for mode=" + mode, map("reason", "replacement_required"));
                }
                content = mode.equals("symbol")
                        ? spliceSymbol(path, file, new String(readBytes(file, path), StandardCharsets.UTF_8),
                                str(item, "symbol"), replacement)
                        : replacement;
            } else {
                throw RpcException.unsupported("unknown_mode", "unknown previewEdit mode " + mode);
            }

            Object syntaxCheck;
            if (content == null) {
                syntaxCheck = map("status", "skipped");
            } else {
                requireSyntax(content, path);
                syntaxCheck = map("status", "passed", "tool", "javac");
            }
            if (!mode.equals("create")) {
                requireVersion(expectedVersion, sha256(readBytes(file, path)), path);
            }
            Map<String, Object> preview = map(
                    "path", path,
                    "mode", mode,
                    "wouldApply", true,
                    "syntaxCheck", syntaxCheck);
            if (content != null) {
                preview.put("newVersion", sha256(content.getBytes(StandardCharsets.UTF_8)));
            }
            return preview;
        }

        // ---- index (wire 1.6.0, §14.1): ranked symbol search

        Map<String, Object> indexSymbols(Map<String, Object> params) throws RpcException {
            String query = str(params, "query", "").trim();
            // §14.1: an empty query is invalid, never a fabricated hit list.
            if (query.isEmpty()) {
                throw RpcException.invalidParams("query_required", "INVALID_PARAMS: query is required");
            }
            int limit = intParam(params, "limit", 50);
            if (limit <= 0) {
                limit = 50;
            }
            List<Map<String, Object>> candidates = new ArrayList<>();
            if (!query.isEmpty()) {
                String needle = query.toLowerCase(Locale.ROOT);
                for (FileModel fm : index().files) {
                    for (Member member : fm.types) {
                        addIndexMatch(candidates, member, fm, needle);
                    }
                    for (Member member : fm.methods) {
                        addIndexMatch(candidates, member, fm, needle);
                    }
                }
            }
            candidates.sort((a, b) -> {
                int rank = Integer.compare((int) a.get("rank"), (int) b.get("rank"));
                if (rank != 0) {
                    return rank;
                }
                return String.valueOf(a.get("symbol")).compareTo(String.valueOf(b.get("symbol")));
            });
            boolean truncated = candidates.size() > limit;
            List<Object> matches = new ArrayList<>();
            for (int i = 0; i < Math.min(limit, candidates.size()); i++) {
                Map<String, Object> match = new LinkedHashMap<>(candidates.get(i));
                match.remove("rank");
                matches.add(match);
            }
            return map("query", query, "matches", matches, "truncated", truncated);
        }

        static void addIndexMatch(List<Map<String, Object>> out, Member member, FileModel fm, String needle) {
            String symbol = member.symbol();
            String lower = symbol.toLowerCase(Locale.ROOT);
            String name = member.name == null ? "" : member.name.toLowerCase(Locale.ROOT);
            int rank;
            if (name.equals(needle) || lower.equals(needle)) {
                rank = 0;
            } else if (name.startsWith(needle) || lower.startsWith(needle)) {
                rank = 1;
            } else if (name.endsWith(needle) || lower.endsWith(needle)) {
                rank = 2;
            } else if (lower.contains(needle)) {
                rank = 3;
            } else {
                return;
            }
            out.add(map(
                    "symbol", symbol,
                    "name", member.name,
                    "kind", member.kind,
                    "path", fm.rel,
                    "line", member.startLine,
                    "rank", rank));
        }

        // ---- query (wire 1.6.0, §14.2): read-only data access over --db

        /** Statement prefixes §14.2 allows; everything else is -32003 query_forbidden. */
        private static final List<String> READ_QUERY_PREFIXES =
                Arrays.asList("SELECT", "EXPLAIN", "PRAGMA", "WITH");

        private static final java.util.regex.Pattern FORBIDDEN_READ_SQL_KEYWORDS =
                java.util.regex.Pattern.compile(
                        "\\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|REPLACE|MERGE|UPSERT|CALL|DO|SET|LOCK|EXEC|EXECUTE|ATTACH|DETACH|VACUUM|REINDEX|GRANT|REVOKE|COPY|LOAD|IMPORT|LOAD_FILE|LO_EXPORT|LO_IMPORT|PG_READ_FILE|PG_READ_BINARY_FILE|PG_LS_DIR|PG_STAT_FILE|PG_WRITE_FILE|DBLINK|DBLINK_EXEC|PG_TERMINATE_BACKEND|PG_CANCEL_BACKEND|SET_CONFIG|COMMIT|ROLLBACK|BEGIN|RELEASE|SAVEPOINT|WRITABLE_SCHEMA)\\b");

        private static final java.util.regex.Pattern INTO_OUTFILE_PATTERN =
                java.util.regex.Pattern.compile("\\bINTO\\s+(OUTFILE|DUMPFILE)\\b");

        /** A call through a quoted name ("pg_read_file"(...)), invisible to the keyword deny-list. */
        private static final java.util.regex.Pattern QUOTED_CALL_PATTERN =
                java.util.regex.Pattern.compile("_QID_\\s*\\(");

        private static final java.util.regex.Pattern MUTATING_PRAGMA_PATTERN =
                java.util.regex.Pattern.compile(
                        "^PRAGMA\\s+(?:[A-Z0-9_]+\\.)?(WRITABLE_SCHEMA|JOURNAL_MODE|SYNCHRONOUS|FOREIGN_KEYS|TEMP_STORE|LOCKING_MODE|AUTO_VACUUM|USER_VERSION|APPLICATION_ID|QUERY_ONLY|WAL_CHECKPOINT|BUSY_TIMEOUT|CACHE_SIZE|MMAP_SIZE|OPTIMIZE|INCREMENTAL_VACUUM|SHRINK_MEMORY|RECURSIVE_TRIGGERS|IGNORE_CHECK_CONSTRAINTS|TRUSTED_SCHEMA)\\b");

        /**
         * Strip SQL line/block comments and quoted literals so checks inspect syntax only.
         * Returns {@code null} on an unclosed comment or quoted literal, and on text that
         * PostgreSQL, MySQL, SQLite and SQL Server would tokenize differently (fail closed).
         */
        static String stripSqlCommentsAndStrings(String sql) {
            StringBuilder out = new StringBuilder(sql.length());
            int n = sql.length();
            int i = 0;
            // Inside [...] SQLite and SQL Server read an identifier where PostgreSQL reads
            // a subscript. Both agree again at `]`, unless a literal or comment hides it.
            boolean inBracket = false;
            while (i < n) {
                char ch = sql.charAt(i);
                char next = i + 1 < n ? sql.charAt(i + 1) : '\0';
                int start = i;
                if (ch == '-' && next == '-') {
                    // MySQL needs whitespace after `--`; otherwise it is arithmetic.
                    if (i + 2 < n && " \t\r\n\u000b\f".indexOf(sql.charAt(i + 2)) < 0) {
                        return null;
                    }
                    i += 2;
                    while (i < n && sql.charAt(i) != '\n') i++;
                    int end = sql.charAt(i - 1) == '\r' ? i - 1 : i;
                    String comment = sql.substring(start, end);
                    // PostgreSQL also ends the comment at a bare CR.
                    if (comment.indexOf('\r') >= 0 || (inBracket && comment.indexOf(']') >= 0)) {
                        return null;
                    }
                    out.append(' ');
                    continue;
                }
                if (ch == '#') {
                    return null;
                }
                if (ch == '$') {
                    if (next == '$') {
                        return null;
                    }
                    if (Character.isLetter(next) || next == '_' || next >= 0x80) {
                        int j = i + 2;
                        while (j < n && (Character.isLetterOrDigit(sql.charAt(j)) || sql.charAt(j) == '_'
                                || sql.charAt(j) >= 0x80)) {
                            j++;
                        }
                        if (j < n && sql.charAt(j) == '$') {
                            return null;
                        }
                    }
                }
                if (ch == '/' && next == '*') {
                    // MySQL / MariaDB executable comment.
                    if (sql.startsWith("!", i + 2) || sql.startsWith("M!", i + 2)) {
                        return null;
                    }
                    i += 2;
                    boolean closed = false;
                    while (i + 1 < n) {
                        if (sql.charAt(i) == '/' && sql.charAt(i + 1) == '*') {
                            return null;
                        }
                        if (sql.charAt(i) == '*' && sql.charAt(i + 1) == '/') {
                            i += 2;
                            closed = true;
                            break;
                        }
                        i++;
                    }
                    if (!closed || (inBracket && sql.substring(start, i).indexOf(']') >= 0)) {
                        return null;
                    }
                    out.append(' ');
                    continue;
                }
                if (ch == '\'' || ch == '"' || ch == '`') {
                    char quote = ch;
                    i++;
                    boolean closed = false;
                    while (i < n) {
                        char cur = sql.charAt(i);
                        if (quote != '`' && cur == '\\' && i + 1 < n && sql.charAt(i + 1) == quote) {
                            return null;
                        }
                        if (cur == quote) {
                            if (i + 1 < n && sql.charAt(i + 1) == quote) {
                                i += 2;
                                continue;
                            }
                            i++;
                            closed = true;
                            break;
                        }
                        i++;
                    }
                    if (!closed || (inBracket && sql.substring(start, i).indexOf(']') >= 0)) {
                        return null;
                    }
                    out.append(quote == '\'' ? " ' ' " : " _QID_ ");
                    continue;
                }
                if (ch == '[') {
                    inBracket = true;
                } else if (ch == ']') {
                    // SQL Server escapes a bracket as ]]; elsewhere it closes two levels.
                    if (next == ']') {
                        return null;
                    }
                    inBracket = false;
                }
                out.append(ch);
                i++;
            }
            return out.toString();
        }

        static String validateReadOnlySql(String sql) {
            String rawStripped = stripSqlCommentsAndStrings(sql);
            if (rawStripped == null) {
                return "unclosed_literal_or_comment";
            }
            String stripped = rawStripped.replaceAll("\\s+", " ").trim().toUpperCase(Locale.ROOT);
            while (stripped.endsWith(";")) {
                stripped = stripped.substring(0, stripped.length() - 1).trim();
            }
            if (stripped.isEmpty()) {
                return "empty_sql";
            }
            if (stripped.contains(";")) {
                return "multiple_statements";
            }
            boolean readOnlyStatement = false;
            for (String prefix : READ_QUERY_PREFIXES) {
                if (stripped.equals(prefix) || stripped.startsWith(prefix + " ")) {
                    readOnlyStatement = true;
                    break;
                }
            }
            if (!readOnlyStatement) {
                return "prefix_forbidden";
            }
            if (FORBIDDEN_READ_SQL_KEYWORDS.matcher(stripped).find()
                    || INTO_OUTFILE_PATTERN.matcher(stripped).find()
                    || QUOTED_CALL_PATTERN.matcher(stripped).find()) {
                return "mutating_keyword";
            }
            if (stripped.startsWith("PRAGMA ")) {
                if (stripped.contains("=") || stripped.contains("(")
                        || MUTATING_PRAGMA_PATTERN.matcher(stripped).find()) {
                    return "mutating_pragma";
                }
            }
            return null;
        }

        Map<String, Object> query(Map<String, Object> params) throws RpcException {
            // §3.1 rule 5 / §14.2: workspace policy keeps the method registered and the
            // capability advertised; the refusal happens before the statement allow-list.
            if (opts.queryDisabled) {
                throw RpcException.permission("query_disabled",
                        "oumv/query is disabled by workspace policy (permissions.query=false)");
            }
            if (blank(opts.dbUrl)) {
                throw RpcException.unsupported("query_unavailable",
                        "no database is wired; start the sidecar with --db <jdbc-url>");
            }
            String sql = str(params, "sql", "").trim();
            if (sql.isEmpty()) {
                throw RpcException.invalidParams("missing_sql", "oumv/query requires a sql string");
            }
            String sqlError = validateReadOnlySql(sql);
            if ("multiple_statements".equals(sqlError)) {
                throw RpcException.security("query_forbidden",
                        "oumv/query accepts a single read-only statement");
            }
            if (sqlError != null) {
                throw RpcException.security("query_forbidden",
                        "only read-only " + String.join("/", READ_QUERY_PREFIXES) + " statements are accepted");
            }
            int limit = 100;
            Object requestedLimit = params.get("limit");
            if (requestedLimit instanceof Number) {
                limit = Math.max(1, Math.min(((Number) requestedLimit).intValue(), 1000));
            }
            List<Object> sqlParams = new ArrayList<>();
            Object rawParams = params.get("params");
            if (rawParams instanceof List) {
                sqlParams.addAll((List<?>) rawParams);
            }

            Properties props = new Properties();
            if (!blank(opts.dbUser)) {
                props.setProperty("user", opts.dbUser);
            }
            if (!blank(opts.dbPasswordEnv)) {
                String password = System.getenv(opts.dbPasswordEnv);
                if (password != null) {
                    props.setProperty("password", password);
                }
            }
            long started = System.nanoTime();
            List<String> columns = new ArrayList<>();
            List<List<Object>> rows = new ArrayList<>();
            boolean truncated = false;
            String password = props.getProperty("password", "");
            String dbKey = opts.dbUrl + "\0" + (opts.dbUser == null ? "" : opts.dbUser) + "\0"
                    + sha256(password.getBytes(StandardCharsets.UTF_8));
            String urlLower = opts.dbUrl.toLowerCase(Locale.ROOT);
            synchronized (queryLock) {
                for (int attempt = 0; attempt < 2; attempt++) {
                    Connection connection = null;
                    boolean fromCache = false;
                    boolean connectionBroken = false;
                    columns.clear();
                    rows.clear();
                    truncated = false;
                    try {
                        boolean hadValidCache = cachedDbConnection != null
                                && dbKey.equals(cachedDbKey)
                                && !isConnectionInvalid(cachedDbConnection);
                        connection = acquireReadOnlyConnection(dbKey, props, urlLower);
                        fromCache = hadValidCache;
                        boolean previousAutoCommit = true;
                        boolean txStarted = false;
                        boolean supportsTx = true;
                        try {
                            previousAutoCommit = connection.getAutoCommit();
                        } catch (SQLException ignored) {
                            supportsTx = false;
                        }
                        if (supportsTx && (urlLower.startsWith("jdbc:mysql:") || urlLower.startsWith("jdbc:mariadb:"))) {
                            if (!previousAutoCommit) {
                                try {
                                    connection.rollback();
                                } catch (SQLException ignored) {
                                    connectionBroken = true;
                                }
                            }
                            try (java.sql.Statement ro = connection.createStatement()) {
                                ro.execute("SET TRANSACTION READ ONLY");
                            } catch (SQLException ignored) {
                                // Driver/DB dialect rejected hint; rollback below still guards writes.
                            }
                        }
                        if (supportsTx && previousAutoCommit) {
                            try {
                                connection.setAutoCommit(false);
                                txStarted = true;
                            } catch (SQLException ignored) {
                                supportsTx = false;
                            }
                        }
                        if (supportsTx && urlLower.startsWith("jdbc:postgresql:")) {
                            try (java.sql.Statement ro = connection.createStatement()) {
                                ro.execute("SET TRANSACTION READ ONLY");
                            } catch (SQLException roErr) {
                                // Do not leave PostgreSQL stuck in an aborted transaction.
                                try {
                                    connection.rollback();
                                } catch (SQLException rbErr) {
                                    connectionBroken = true;
                                }
                                if (isTransientSqlError(roErr)) {
                                    throw roErr;
                                }
                            }
                        }
                        try (PreparedStatement statement = connection.prepareStatement(sql)) {
                            statement.setMaxRows(limit + 1);
                            for (int index = 0; index < sqlParams.size(); index++) {
                                statement.setObject(index + 1, sqlParams.get(index));
                            }
                            boolean hasResultSet = statement.execute();
                            if (!hasResultSet) {
                                throw RpcException.security("query_forbidden",
                                        "the statement produced no result set; only reads are accepted");
                            }
                            try (ResultSet resultSet = statement.getResultSet()) {
                                ResultSetMetaData meta = resultSet.getMetaData();
                                int columnCount = meta.getColumnCount();
                                for (int column = 1; column <= columnCount; column++) {
                                    columns.add(meta.getColumnLabel(column));
                                }
                                while (resultSet.next()) {
                                    if (rows.size() >= limit) {
                                        truncated = true;
                                        break;
                                    }
                                    List<Object> row = new ArrayList<>(columnCount);
                                    for (int column = 1; column <= columnCount; column++) {
                                        Object value = resultSet.getObject(column);
                                        // JSON-safe: a driver may hand back a binary/blob object.
                                        row.add(value == null || value instanceof Number || value instanceof Boolean
                                                || value instanceof String ? value : String.valueOf(value));
                                    }
                                    rows.add(row);
                                }
                            }
                        } finally {
                            // Always roll back manual transactions (even when previousAutoCommit was false)
                            // so a failed query cannot leave a cached PostgreSQL connection aborted.
                            if (supportsTx && (txStarted || !previousAutoCommit)) {
                                try {
                                    connection.rollback();
                                } catch (SQLException ignored) {
                                    connectionBroken = true;
                                }
                            }
                            if (txStarted && previousAutoCommit) {
                                try {
                                    connection.setAutoCommit(true);
                                } catch (SQLException ignored) {
                                    connectionBroken = true;
                                }
                            }
                        }
                        break;
                    } catch (SQLException error) {
                        boolean transientErr = isTransientSqlError(error);
                        if (connection == null || transientErr || isConnectionInvalid(connection)) {
                            connectionBroken = true;
                        }
                        if (fromCache && attempt == 0 && transientErr) {
                            continue;
                        }
                        throw new RpcException(-32603, "INTERNAL_ERROR: query failed: " + error.getMessage(),
                                map("reason", "query_failed", "driver", error.getClass().getSimpleName()));
                    } finally {
                        if (connectionBroken) {
                            closeDbConnectionLocked();
                        }
                    }
                }
            }
            return map(
                    "columns", columns,
                    "rows", rows,
                    "rowCount", rows.size(),
                    "truncated", truncated,
                    "driver", "jdbc",
                    "durationMs", (System.nanoTime() - started) / 1_000_000L,
                    "limit", limit);
        }

        private Connection acquireReadOnlyConnection(String dbKey, Properties props, String urlLower)
                throws SQLException {
            if (cachedDbConnection != null && dbKey.equals(cachedDbKey) && !isConnectionInvalid(cachedDbConnection)) {
                return cachedDbConnection;
            }
            closeDbConnectionLocked();
            Connection conn = DriverManager.getConnection(opts.dbUrl, props);
            // Downstream callers cannot promote this connection to a writer.
            try {
                conn.setReadOnly(true);
            } catch (SQLException ignored) {
                // Some drivers refuse the hint; read-only tx + rollback below still hold.
            }
            if (urlLower.startsWith("jdbc:sqlite:")) {
                try (java.sql.Statement ro = conn.createStatement()) {
                    ro.execute("PRAGMA query_only = 1");
                } catch (SQLException ignored) {
                    // Driver did not accept session read-only pragma; tx rollback still rolls back writes.
                }
            }
            cachedDbConnection = conn;
            cachedDbKey = dbKey;
            return conn;
        }

        private static boolean isTransientSqlError(SQLException err) {
            String state = err.getSQLState();
            if (state != null) {
                if (state.startsWith("08") || state.equals("57P01") || state.equals("57P02") || state.equals("57P03")) {
                    return true;
                }
            }
            int code = err.getErrorCode();
            if (code == 2006 || code == 2013) {
                return true;
            }
            String msg = err.getMessage() == null ? "" : err.getMessage().toLowerCase(Locale.ROOT);
            return msg.contains("connection reset") || msg.contains("broken pipe")
                    || msg.contains("server has gone away") || msg.contains("lost connection");
        }

        private static boolean isConnectionInvalid(Connection conn) {
            try {
                if (conn.isClosed()) {
                    return true;
                }
                return !conn.isValid(2);
            } catch (Throwable ignored) {
                try {
                    return conn.isClosed();
                } catch (SQLException err) {
                    return true;
                }
            }
        }

        private void closeDbConnectionLocked() {
            Connection conn = cachedDbConnection;
            cachedDbConnection = null;
            cachedDbKey = null;
            if (conn != null) {
                try {
                    conn.close();
                } catch (SQLException ignored) {
                }
            }
        }

        void closeDbConnection() {
            synchronized (queryLock) {
                closeDbConnectionLocked();
            }
        }

        // ---- build (wire 1.6.0, §14.3): run a command, return structured diagnostics

        static boolean repoBuildPolicyTrusted() {
            String raw = System.getenv("TOKENSAFE_OUMV_ALLOW_REPO_BUILD");
            if (raw == null) return false;
            String normalized = raw.trim().toLowerCase(Locale.ROOT);
            return normalized.equals("1") || normalized.equals("true") || normalized.equals("yes");
        }

        List<Path> trustedBuildPolicyPaths() {
            List<Path> paths = new ArrayList<>();
            if (repoBuildPolicyTrusted()) {
                paths.add(ws.root.resolve(".tokensafe").resolve("oumv.json"));
            }
            String home = System.getProperty("user.home");
            if (home != null && !home.isBlank()) {
                paths.add(Path.of(home, ".tokensafe", "oumv.json"));
            }
            return paths;
        }

        /** Split a shell-style command string into argv without invoking /bin/sh. */
        static List<String> tokenizeCommand(String command) throws RpcException {
            List<String> argv = new ArrayList<>();
            StringBuilder current = new StringBuilder();
            boolean inToken = false;
            char quote = '\0';
            for (int i = 0; i < command.length(); i++) {
                char ch = command.charAt(i);
                if (ch == '\0') {
                    throw RpcException.invalidParams("invalid_command", "command contains NUL byte");
                }
                if (quote != '\0') {
                    if (ch == quote) {
                        quote = '\0';
                        inToken = true;
                    } else if (quote == '"' && ch == '\\' && i + 1 < command.length()) {
                        current.append(command.charAt(++i));
                        inToken = true;
                    } else {
                        current.append(ch);
                        inToken = true;
                    }
                    continue;
                }
                if (ch == '\'' || ch == '"') {
                    quote = ch;
                    inToken = true;
                    continue;
                }
                if (ch == '\\' && i + 1 < command.length()) {
                    current.append(command.charAt(++i));
                    inToken = true;
                    continue;
                }
                if (Character.isWhitespace(ch)) {
                    if (inToken) {
                        argv.add(current.toString());
                        current.setLength(0);
                        inToken = false;
                    }
                    continue;
                }
                current.append(ch);
                inToken = true;
            }
            if (quote != '\0') {
                throw RpcException.invalidParams("invalid_command", "unterminated quote in command");
            }
            if (inToken) {
                argv.add(current.toString());
            }
            if (argv.isEmpty()) {
                throw RpcException.invalidParams("invalid_command", "empty build command");
            }
            return argv;
        }

        private record BuildCommandSpec(String displayCommand, List<String> argv, String source) {}

        /** §14.3 allowlist: options/env plus trusted user policy (or repo policy when opted in). */
        boolean buildCommandAllowed(String command) {
            List<String> allowed = new ArrayList<>(List.of("true", "false"));
            if (opts.buildAllowlist != null) {
                for (String entry : opts.buildAllowlist.split(",")) {
                    allowed.add(entry.trim());
                }
            }
            for (Path policyPath : trustedBuildPolicyPaths()) {
                try {
                    if (!Files.exists(policyPath)) continue;
                    String raw = Files.readString(policyPath);
                    Object parsed = Json.parse(raw);
                    if (parsed instanceof Map<?, ?>) {
                        Object build = ((Map<?, ?>) parsed).get("build");
                        if (build instanceof Map<?, ?>) {
                            Object list = ((Map<?, ?>) build).get("allowlist");
                            if (list instanceof List<?>) {
                                for (Object entry : (List<?>) list) {
                                    allowed.add(String.valueOf(entry).trim());
                                }
                            }
                        }
                    }
                } catch (Exception ignored) {
                    // Unreadable policy file: keep other configured entries.
                }
            }
            return allowed.contains(command.trim());
        }

        Map<String, Object> build(Map<String, Object> params) throws RpcException {
            String requested = str(params, "command", "").trim();
            if (!requested.isEmpty() && !buildCommandAllowed(requested)) {
                throw RpcException.security("build_command_not_allowed",
                        "build command is not in the configured allowlist "
                                + "(set TOKENSAFE_OUMV_BUILD_ALLOWLIST or trusted ~/.tokensafe/oumv.json build.allowlist)");
            }
            String command = requested;
            List<String> argv;
            String source = requested.isEmpty() ? "" : "client";
            if (command.isEmpty()) {
                // No client command: run what the project declared (trusted policy, then
                // the Maven/Gradle wrapper). The per-file verify template answers
                // "does this file compile", not "does the project build", so it
                // is never the build default.
                BuildCommandSpec declared = projectBuildCommand();
                if (declared == null) {
                    return map(
                            "status", "skipped",
                            "command", "none",
                            "commandSource", "none",
                            "diagnostics", list(),
                            "skipReason", "no build command is declared in this project; set TOKENSAFE_OUMV_ALLOW_REPO_BUILD=1 for .tokensafe/oumv.json or pass command",
                            "durationMs", 0.0);
                }
                command = declared.displayCommand();
                argv = declared.argv();
                source = declared.source();
            } else {
                argv = tokenizeCommand(command);
            }
            long started = System.nanoTime();
            VerifyRun run = runCommandArgv(argv, command, intParam(params, "timeoutMs", 0), tokenFor(params));
            List<Object> diagnostics = new ArrayList<>();
            if (!run.passed) {
                diagnostics.add(map(
                        "severity", "error",
                        "source", "build",
                        "message", truncate(run.output, 2000),
                        "tool", command));
            }
            return map(
                    "status", run.passed ? "passed" : "failed",
                    "command", command,
                    "commandSource", source,
                    "diagnostics", diagnostics,
                    "durationMs", (System.nanoTime() - started) / 1_000_000.0);
        }

        /** The command THIS project declared from trusted policies or standard wrappers, or null. */
        BuildCommandSpec projectBuildCommand() {
            for (Path policyPath : trustedBuildPolicyPaths()) {
                try {
                    if (!Files.exists(policyPath)) continue;
                    Object parsed = Json.parse(Files.readString(policyPath));
                    if (parsed instanceof Map<?, ?> policy) {
                        Object commands = policy.get("commands");
                        Object declared = commands instanceof Map<?, ?> cm ? cm.get("build") : null;
                        if (declared == null && policy.get("build") instanceof Map<?, ?> buildTable) {
                            declared = buildTable.get("command");
                        }
                        if (declared instanceof List<?> list) {
                            List<String> argv = new ArrayList<>();
                            StringBuilder display = new StringBuilder();
                            for (Object part : list) {
                                String value = String.valueOf(part).trim();
                                if (value.isEmpty()) continue;
                                argv.add(value);
                                if (display.length() > 0) display.append(' ');
                                display.append(value.indexOf(' ') >= 0 ? shellQuote(value) : value);
                            }
                            if (!argv.isEmpty()) {
                                return new BuildCommandSpec(display.toString(), argv, "policy");
                            }
                        } else if (declared instanceof String text && !text.trim().isEmpty()) {
                            String trimmed = text.trim();
                            return new BuildCommandSpec(trimmed, tokenizeCommand(trimmed), "policy");
                        }
                    }
                } catch (Exception ignored) {
                    // Unreadable/invalid policy file: try next source.
                }
            }
            Path mvnw = ws.root.resolve("mvnw");
            if (Files.exists(ws.root.resolve("pom.xml"))) {
                if (Files.isExecutable(mvnw)) {
                    List<String> argv = List.of(mvnw.toString(), "-q", "package");
                    return new BuildCommandSpec(String.join(" ", argv), argv, "project");
                }
                if (onPath("mvn")) {
                    List<String> argv = List.of("mvn", "-q", "package");
                    return new BuildCommandSpec("mvn -q package", argv, "project");
                }
                return null;
            }
            for (String name : new String[]{"build.gradle", "build.gradle.kts"}) {
                if (!Files.exists(ws.root.resolve(name))) continue;
                Path gradlew = ws.root.resolve("gradlew");
                if (Files.isExecutable(gradlew)) {
                    List<String> argv = List.of(gradlew.toString(), "build");
                    return new BuildCommandSpec(String.join(" ", argv), argv, "project");
                }
                if (onPath("gradle")) {
                    List<String> argv = List.of("gradle", "build");
                    return new BuildCommandSpec("gradle build", argv, "project");
                }
                return null;
            }
            Path makefile = ws.root.resolve("Makefile");
            try {
                for (String line : Files.readAllLines(makefile)) {
                    if (line.startsWith("\t") || line.startsWith("#") || !line.contains(":")) continue;
                    if (line.substring(0, line.indexOf(':')).trim().equals("build")) {
                        return new BuildCommandSpec("make build", List.of("make", "build"), "project");
                    }
                }
            } catch (Exception ignored) {
                // No Makefile.
            }
            return null;
        }

        boolean onPath(String executable) {
            String path = System.getenv().getOrDefault("PATH", "");
            for (String dir : path.split(java.io.File.pathSeparator)) {
                if (!dir.isEmpty() && Files.isExecutable(Path.of(dir, executable))) return true;
            }
            return false;
        }

        CancelToken tokenFor(Map<String, Object> params) {
            String requestId = str(params, "requestId", "").trim();
            return requestId.isEmpty() ? null : cancellations.get(requestId);
        }

        VerifyRun runCommand(String command, int timeoutMs, CancelToken token) throws RpcException {
            return runCommandArgv(tokenizeCommand(command), command, timeoutMs, token);
        }

        VerifyRun runCommandArgv(List<String> argv, String displayCommand, int timeoutMs, CancelToken token)
                throws RpcException {
            VerifyRun run = new VerifyRun();
            run.command = displayCommand;
            long effectiveTimeout = timeoutMs > 0 ? timeoutMs : opts.verifyTimeoutMs;
            Process process = null;
            try {
                ProcessBuilder builder = new ProcessBuilder(argv);
                builder.directory(ws.root.toFile());
                builder.redirectErrorStream(true);
                process = builder.start();
                if (token != null) {
                    token.process = process;
                    if (token.cancelled) {
                        process.destroyForcibly();
                    }
                }
                ByteArrayOutputStream buffer = new ByteArrayOutputStream();
                InputStream stream = process.getInputStream();
                byte[] chunk = new byte[8192];
                long deadline = System.currentTimeMillis() + Math.max(1000L, effectiveTimeout);
                boolean timedOut = false;
                while (true) {
                    while (stream.available() > 0) {
                        int read = stream.read(chunk);
                        if (read < 0) {
                            break;
                        }
                        if (buffer.size() < 200_000) {
                            buffer.write(chunk, 0, read);
                        }
                    }
                    if (process.isAlive()) {
                        if (token != null && token.cancelled) {
                            process.destroyForcibly();
                            throw RpcException.runtimeUnavailable("cancelled", "request cancelled");
                        }
                        if (System.currentTimeMillis() > deadline) {
                            timedOut = true;
                            process.destroyForcibly();
                            break;
                        }
                        Thread.sleep(10);
                    } else {
                        break;
                    }
                }
                if (timedOut) {
                    throw RpcException.runtimeUnavailable("timeout",
                            "build timed out after " + effectiveTimeout + " ms");
                } else if (token != null && token.cancelled) {
                    // A cancel that killed the child before the loop observed it
                    // still answers the §3 cancellation error, not a verdict.
                    throw RpcException.runtimeUnavailable("cancelled", "request cancelled");
                } else {
                    run.exitCode = process.exitValue();
                    run.passed = run.exitCode == 0;
                    run.output = truncate(buffer.toString(StandardCharsets.UTF_8), 4000);
                }
            } catch (IOException err) {
                // Killing the child closes its stream mid-read; that is the cancel,
                // not a failed build command.
                if (token != null && token.cancelled) {
                    throw RpcException.runtimeUnavailable("cancelled", "request cancelled");
                }
                throw RpcException.runtimeUnavailable("build_command_failed",
                        "cannot execute build command: " + err.getMessage());
            } catch (InterruptedException err) {
                Thread.currentThread().interrupt();
                throw RpcException.internal("build interrupted");
            } finally {
                if (process != null && process.isAlive()) {
                    process.destroyForcibly();
                }
            }
            return run;
        }

        // ---- cancel (wire 1.6.0, §3)

        Map<String, Object> cancel(Map<String, Object> params) throws RpcException {
            String requestId = str(params, "requestId", "").trim();
            String target = str(params, "target", "").trim();
            boolean targetLast = target.equals("last");
            if (requestId.isEmpty() && targetLast) {
                requestId = lastRequestId;
            }
            if (requestId.isEmpty()) {
                throw RpcException.validation("request_id_required",
                        "requestId is required (or target=\"last\")", null);
            }
            pruneFinishedRequests();
            CancelToken token = cancellations.get(requestId);
            if (token != null) {
                token.cancelled = true;
                Process process = token.process;
                if (process != null) {
                    process.destroyForcibly();
                }
                return map(
                        "cancelled", true,
                        "requestId", requestId,
                        "reason", "cancellation_requested");
            }
            if (finishedRequests.containsKey(requestId)) {
                return map(
                        "cancelled", false,
                        "requestId", requestId,
                        "finished", true,
                        "reason", "finished");
            }
            if (targetLast) {
                return map("cancelled", false, "finished", true, "reason", "not_running");
            }
            return map("cancelled", false, "requestId", requestId, "reason", "not_running");
        }

        void pruneFinishedRequests() {
            long cutoff = System.currentTimeMillis() - 60_000L;
            finishedRequests.entrySet().removeIf(entry -> entry.getValue() < cutoff);
        }

        Map<String, Object> replaceFile(String requestedPath, Path file, String replacement,
                String expectedVersion, String symbol) throws RpcException {
            if (!Files.isRegularFile(file)) {
                throw RpcException.resourceNotFound("file_not_found", "file does not exist: " + requestedPath);
            }
            byte[] current = readBytes(file, requestedPath);
            String currentVersion = sha256(current);
            if (blank(replacement)) {
                throw RpcException.validation("replacement_required",
                        "replacement is required for mode=replace", map("path", requestedPath));
            }
            SyntaxResult syntax = javaSyntaxCheck(replacement);
            if (!syntax.status.equals("passed")) {
                throw RpcException.syntax("pre-flight syntax check failed for " + requestedPath, syntax.error);
            }
            requireVersion(expectedVersion, currentVersion, requestedPath);
            Path backup = backupOrFail(file);
            byte[] next = replacement.getBytes(StandardCharsets.UTF_8);
            writeOrFail(file, next);
            Map<String, Object> result = map(
                    "status", "APPLIED",
                    "path", requestedPath,
                    "newVersion", sha256(next),
                    "syntaxCheck", syntax.toMap(),
                    "backupPath", backup.toString());
            if (!blank(symbol)) {
                result.put("symbol", symbol);
            }
            return result;
        }

        Map<String, Object> createFile(String requestedPath, Path file, String replacement,
                String expectedVersion) throws RpcException {
            if (Files.exists(file)) {
                throw RpcException.conflict("file_exists",
                        "file already exists; use mode=replace with its version", map("path", requestedPath));
            }
            if (blank(replacement)) {
                throw RpcException.validation("replacement_required",
                        "replacement is required for mode=create", map("path", requestedPath));
            }
            SyntaxResult syntax = javaSyntaxCheck(replacement);
            if (!syntax.status.equals("passed")) {
                throw RpcException.syntax("pre-flight syntax check failed for " + requestedPath, syntax.error);
            }
            if (!blank(expectedVersion)) {
                throw RpcException.validation("create_forbids_version",
                        "expectedVersion must be omitted for mode=create (a create never overwrites)",
                        map("path", requestedPath, "expectedVersion", expectedVersion));
            }
            byte[] next = replacement.getBytes(StandardCharsets.UTF_8);
            writeOrFail(file, next);
            return map(
                    "status", "APPLIED",
                    "path", requestedPath,
                    "newVersion", sha256(next),
                    "syntaxCheck", syntax.toMap(),
                    "created", true);
        }

        Map<String, Object> patchFile(Map<String, Object> params, String requestedPath, Path file,
                String replacement, String expectedVersion) throws RpcException {
            if (!Files.isRegularFile(file)) {
                throw RpcException.resourceNotFound("file_not_found", "file does not exist: " + requestedPath);
            }
            Object rawHunks = params.get("hunks");
            List<?> hunks = rawHunks instanceof List ? (List<?>) rawHunks : Collections.emptyList();
            if (hunks.isEmpty()) {
                throw RpcException.validation("hunks_required",
                        "hunks is required for mode=patch", map("path", requestedPath));
            }
            byte[] currentBytes = readBytes(file, requestedPath);
            String currentText = new String(currentBytes, StandardCharsets.UTF_8);
            String currentVersion = sha256(currentBytes);
            String patched = currentText;
            for (int index = 0; index < hunks.size(); index++) {
                Object raw = hunks.get(index);
                if (!(raw instanceof Map)) {
                    throw RpcException.validation("hunk_invalid", "hunk " + index + " is not an object",
                            map("hunk", index));
                }
                Map<?, ?> hunk = (Map<?, ?>) raw;
                Object targetValue = hunk.get("target");
                Object replacementValue = hunk.get("replacement");
                String target = targetValue instanceof String ? (String) targetValue : null;
                String hunkReplacement = replacementValue instanceof String ? (String) replacementValue : "";
                if (blank(target)) {
                    throw RpcException.validation("target_required", "hunk " + index + " has an empty target",
                            map("hunk", index));
                }
                patched = applyHunk(patched, index, target, hunkReplacement,
                        intOf(hunk.get("startLine")), intOf(hunk.get("endLine")),
                        Boolean.TRUE.equals(hunk.get("replaceAll")));
            }
            // §4.3 guard order: the syntax pre-flight (step 3) runs before the
            // expectedVersion rules (steps 4-5).
            SyntaxResult syntax = javaSyntaxCheck(patched);
            if (!syntax.status.equals("passed")) {
                throw RpcException.syntax("pre-flight syntax check failed for the patched " + requestedPath,
                        syntax.error);
            }
            requireVersion(expectedVersion, currentVersion, requestedPath);
            Path backup = backupOrFail(file);
            byte[] next = patched.getBytes(StandardCharsets.UTF_8);
            writeOrFail(file, next);
            return map(
                    "status", "APPLIED",
                    "path", requestedPath,
                    "newVersion", sha256(next),
                    "syntaxCheck", syntax.toMap(),
                    "hunksApplied", hunks.size(),
                    "backupPath", backup.toString());
        }

        static int intOf(Object value) {
            if (value instanceof Number) {
                return ((Number) value).intValue();
            }
            if (value instanceof String) {
                try {
                    return Integer.parseInt((String) value);
                } catch (NumberFormatException ignored) {
                    return 0;
                }
            }
            return 0;
        }

        /** Exact-snippet splice with the spec §4.3 uniqueness rules. */
        static String applyHunk(String text, int index, String target, String replacement,
                int startLine, int endLine, boolean replaceAll) throws RpcException {
            int from = 0;
            int to = text.length();
            if (startLine > 0 || endLine > 0) {
                SourceText source = new SourceText(text);
                int start = startLine > 0 ? startLine : 1;
                int end = endLine > 0 ? endLine : source.lineCount();
                if (start > source.lineCount()) {
                    start = source.lineCount();
                }
                if (end > source.lineCount()) {
                    end = source.lineCount();
                }
                if (end < start) {
                    throw RpcException.validation("inverted_line_range",
                            "hunk " + index + " endLine precedes startLine", map("hunk", index));
                }
                from = source.starts[start - 1];
                to = end >= source.lineCount() ? text.length() : source.starts[end] - 1;
            }
            if (to < from) {
                to = from;
            }
            String region = text.substring(from, to);
            int count = countOccurrences(region, target);
            if (count == 0) {
                Map<String, Object> data = map("reason", "target_not_found", "hunk", index);
                // Wire 1.7.0: a miss is actionable. If the target exists in the file
                // but outside the requested window, say where it is; otherwise name
                // the nearest resembling lines and the window that would contain them.
                List<Object> outside = occurrenceDetails(text, target, 0);
                if (!outside.isEmpty()) {
                    int foundLine = ((Number) ((Map<?, ?>) outside.get(0)).get("line")).intValue();
                    int lineCount = new SourceText(text).lineCount();
                    int start = Math.max(1, foundLine - 3);
                    int end = Math.min(lineCount, foundLine + newlineCount(target) + 2);
                    data.put("occurrences", outside);
                    data.put("suggestedWindow", map("startLine", start, "endLine", end));
                } else {
                    NearestHint hint = nearestLineMatches(text, target);
                    if (hint != null) {
                        data.put("nearest", hint.nearest);
                        data.put("suggestedWindow", hint.window);
                    }
                }
                throw new RpcException(-32009,
                        "RESOURCE_NOT_FOUND: hunk " + index + " target does not occur in the file", data);
            }
            if (count > 1 && !replaceAll) {
                Map<String, Object> data = map("hunk", index, "count", count,
                        "lines", occurrenceLines(region, from, text, target));
                throw RpcException.validation("target_not_unique",
                        "hunk " + index + " target occurs " + count
                                + " times; narrow it with startLine/endLine or set replaceAll",
                        data);
            }
            String spliced = replaceAll
                    ? region.replace(target, replacement)
                    : replaceFirst(region, target, replacement);
            return text.substring(0, from) + spliced + text.substring(to);
        }

        static int countOccurrences(String region, String target) {
            int count = 0;
            int index = 0;
            while (true) {
                int found = region.indexOf(target, index);
                if (found < 0) {
                    return count;
                }
                count++;
                index = found + target.length();
            }
        }

        static String replaceFirst(String region, String target, String replacement) {
            int index = region.indexOf(target);
            if (index < 0) {
                return region;
            }
            return region.substring(0, index) + replacement + region.substring(index + target.length());
        }

        static List<Object> occurrenceLines(String region, int from, String whole, String target) {
            List<Object> lines = new ArrayList<>();
            SourceText source = new SourceText(whole);
            int offset = 0;
            while (lines.size() < 5) {
                int found = region.indexOf(target, offset);
                if (found < 0) {
                    break;
                }
                lines.add(source.lineOf(from + found));
                offset = found + target.length();
            }
            return lines;
        }

        static int newlineCount(String value) {
            int count = 0;
            for (int index = 0; index < value.length(); index++) {
                if (value.charAt(index) == '\n') {
                    count++;
                }
            }
            return count;
        }

        /** Leading characters two strings share (the wire 1.7.0 nearest-line probe). */
        static int commonPrefixLen(String a, String b) {
            int limit = Math.min(a.length(), b.length());
            int index = 0;
            while (index < limit && a.charAt(index) == b.charAt(index)) {
                index++;
            }
            return index;
        }

        /**
         * Wire 1.7.0: one hunk match as {@code {line,text}} (at most five), compacted
         * so a caller can retry with a scoped hunk without another read.
         */
        static List<Object> occurrenceDetails(String region, String target, int lineOffset) {
            List<Object> out = new ArrayList<>();
            int offset = 0;
            while (out.size() < 5) {
                int found = region.indexOf(target, offset);
                if (found < 0) {
                    break;
                }
                int line = lineOffset + 1 + newlineCount(region.substring(0, found));
                int lineStart = region.lastIndexOf('\n', found - 1) + 1;
                int lineEnd = region.indexOf('\n', found);
                if (lineEnd < 0) {
                    lineEnd = region.length();
                }
                String text = region.substring(lineStart, lineEnd).trim();
                if (text.length() > 200) {
                    text = text.substring(0, 200);
                }
                out.add(map("line", line, "text", text));
                offset = found + target.length();
            }
            return out;
        }

        static final class NearestCandidate {
            final int line;
            final String text;
            final int score;

            NearestCandidate(int line, String text, int score) {
                this.line = line;
                this.text = text;
                this.score = score;
            }
        }

        /** The wire 1.7.0 `nearest` list plus the window that would contain it. */
        static final class NearestHint {
            final List<Object> nearest;
            final Map<String, Object> window;

            NearestHint(List<Object> nearest, Map<String, Object> window) {
                this.nearest = nearest;
                this.window = window;
            }
        }

        /**
         * Wire 1.7.0: find up to five lines that resemble the hunk target when the
         * target itself occurs nowhere in the file. The probe is up to three longest
         * non-empty, non-comment target lines: an exact line wins, then substring
         * containment, then a shared prefix of at least six characters. The suggested
         * window brackets the best match so a retry can be scoped in one call.
         */
        static NearestHint nearestLineMatches(String text, String target) {
            List<String> probes = new ArrayList<>();
            for (String line : target.split("\n", -1)) {
                String trimmed = line.trim();
                if (trimmed.length() >= 6 && !trimmed.startsWith("//")) {
                    probes.add(trimmed);
                }
            }
            if (probes.isEmpty()) {
                return null;
            }
            probes.sort(Comparator.comparingInt(String::length).reversed());
            if (probes.size() > 3) {
                probes = new ArrayList<>(probes.subList(0, 3));
            }
            List<NearestCandidate> matches = new ArrayList<>();
            String[] lines = text.split("\n", -1);
            for (int index = 0; index < lines.length; index++) {
                String trimmed = lines[index].trim();
                if (trimmed.isEmpty()) {
                    continue;
                }
                int score = 0;
                for (String probe : probes) {
                    int current = 0;
                    if (trimmed.equals(probe)) {
                        current = 4;
                    } else if (trimmed.contains(probe) || probe.contains(trimmed)) {
                        current = 3;
                    } else if (commonPrefixLen(trimmed, probe) >= 6) {
                        current = 2;
                    }
                    if (current > score) {
                        score = current;
                    }
                }
                if (score > 0) {
                    matches.add(new NearestCandidate(index + 1, trimmed, score));
                }
            }
            if (matches.isEmpty()) {
                return null;
            }
            matches.sort((a, b) -> a.score != b.score
                    ? Integer.compare(b.score, a.score)
                    : Integer.compare(a.line, b.line));
            if (matches.size() > 5) {
                matches = new ArrayList<>(matches.subList(0, 5));
            }
            List<Object> nearest = new ArrayList<>();
            for (NearestCandidate match : matches) {
                String lineText = match.text.length() > 200 ? match.text.substring(0, 200) : match.text;
                nearest.add(map("line", match.line, "text", lineText));
            }
            int lineCount = new SourceText(text).lineCount();
            int start = Math.max(1, matches.get(0).line - 3);
            int end = Math.min(lineCount, matches.get(0).line + newlineCount(target) + 2);
            return new NearestHint(nearest, map("startLine", start, "endLine", end));
        }

        Map<String, Object> deleteFile(String requestedPath, Path file, String replacement,
                String expectedVersion) throws RpcException {
            if (!Files.isRegularFile(file)) {
                throw RpcException.resourceNotFound("file_not_found", "file does not exist: " + requestedPath);
            }
            if (!blank(replacement)) {
                throw RpcException.validation("replacement_forbidden",
                        "replacement must be omitted for mode=delete", map("path", requestedPath));
            }
            byte[] current = readBytes(file, requestedPath);
            String currentVersion = sha256(current);
            requireVersion(expectedVersion, currentVersion, requestedPath);
            Path backup = backupOrFail(file);
            try {
                Files.delete(file);
            } catch (IOException err) {
                throw RpcException.internal("failed to delete " + requestedPath + ": " + err.getMessage());
            }
            return map(
                    "status", "APPLIED",
                    "path", requestedPath,
                    "deleted", true,
                    "syntaxCheck", map("status", "skipped"),
                    "backupPath", backup.toString());
        }

        Map<String, Object> renameFile(Map<String, Object> params, String requestedPath, Path file,
                String replacement, String expectedVersion) throws RpcException {
            String renameTo = str(params, "renameTo");
            if (blank(renameTo)) {
                throw RpcException.validation("rename_to_required",
                        "renameTo is required for mode=rename", map("path", requestedPath));
            }
            Path target = ws.resolve(renameTo); // guard 1 also covers renameTo
            if (!Files.isRegularFile(file)) {
                throw RpcException.resourceNotFound("file_not_found", "file does not exist: " + requestedPath);
            }
            if (Files.exists(target)) {
                throw RpcException.conflict("target_exists",
                        "rename target already exists: " + renameTo, map("renameTo", renameTo));
            }
            if (!blank(replacement)) {
                throw RpcException.validation("replacement_forbidden",
                        "replacement must be omitted for mode=rename", map("path", requestedPath));
            }
            byte[] current = readBytes(file, requestedPath);
            requireVersion(expectedVersion, sha256(current), requestedPath);
            try {
                if (target.getParent() != null) {
                    Files.createDirectories(target.getParent());
                }
                Files.move(file, target);
            } catch (IOException err) {
                throw RpcException.internal("failed to rename " + requestedPath + ": " + err.getMessage());
            }
            return map(
                    "status", "APPLIED",
                    "path", requestedPath,
                    "newPath", renameTo,
                    "syntaxCheck", map("status", "skipped"));
        }

        /** Whole-file text a symbol edit would write; shared by applyEdit and previewEdit. */
        String spliceSymbol(String requestedPath, Path file, String text, String symbol, String replacement)
                throws RpcException {
            if (blank(symbol)) {
                throw RpcException.validation("symbol_required",
                        "symbol is required for mode=symbol", map("path", requestedPath));
            }
            FileModel fm = new FileModel(ws.relative(file), file, text);
            scanBody(fm, 0, text.length(), 0, null);
            Member member = resolveSymbol(fm, symbol);
            if (member == null) {
                throw RpcException.resourceNotFound("symbol_not_found",
                        "symbol " + symbol + " does not exist in " + requestedPath);
            }
            return text.substring(0, member.startOffset)
                    + (replacement == null ? "" : replacement)
                    + text.substring(member.endOffset);
        }

        Map<String, Object> symbolReplace(String requestedPath, Path file, String replacement,
                String expectedVersion, String symbol) throws RpcException {
            if (!Files.isRegularFile(file)) {
                throw RpcException.resourceNotFound("file_not_found", "file does not exist: " + requestedPath);
            }
            byte[] currentBytes = readBytes(file, requestedPath);
            String spliced = spliceSymbol(requestedPath, file, new String(currentBytes, StandardCharsets.UTF_8),
                    symbol, replacement);
            SyntaxResult syntax = javaSyntaxCheck(spliced);
            if (!syntax.status.equals("passed")) {
                throw RpcException.syntax("pre-flight syntax check failed for the symbol edit in " + requestedPath,
                        syntax.error);
            }
            requireVersion(expectedVersion, sha256(currentBytes), requestedPath);
            Path backup = backupOrFail(file);
            byte[] next = spliced.getBytes(StandardCharsets.UTF_8);
            writeOrFail(file, next);
            return map(
                    "status", "APPLIED",
                    "path", requestedPath,
                    "symbol", symbol,
                    "newVersion", sha256(next),
                    "syntaxCheck", syntax.toMap(),
                    "backupPath", backup.toString());
        }

        static void requireVersion(String expectedVersion, String currentVersion, String path)
                throws RpcException {
            if (blank(expectedVersion)) {
                throw RpcException.validation("expected_version_required",
                        "expectedVersion is required to edit an existing file — call oumv/getSource "
                                + "(or observe L3) and pass its version",
                        map("path", path, "actualVersion", currentVersion));
            }
            if (!expectedVersion.equals(currentVersion)) {
                throw RpcException.conflict("version_mismatch",
                        "version mismatch: expected " + expectedVersion + ", current is " + currentVersion,
                        map("expectedVersion", expectedVersion, "actualVersion", currentVersion));
            }
        }

        byte[] readBytes(Path file, String requestedPath) throws RpcException {
            try {
                return Files.readAllBytes(file);
            } catch (IOException err) {
                throw RpcException.resourceNotFound("file_not_found", "cannot read " + requestedPath);
            }
        }

        Path backupOrFail(Path file) throws RpcException {
            try {
                return ws.backup(file);
            } catch (IOException err) {
                throw RpcException.internal("failed to write backup for " + ws.relative(file) + ": "
                        + err.getMessage());
            }
        }

        void writeOrFail(Path file, byte[] bytes) throws RpcException {
            try {
                ws.atomicWrite(file, bytes);
            } catch (IOException err) {
                throw RpcException.internal("failed to persist " + ws.relative(file) + ": " + err.getMessage());
            }
        }

        // ---- understand

        Map<String, Object> understand(Map<String, Object> params) throws RpcException {
            String query = str(params, "query", "").trim().toLowerCase(Locale.ROOT);
            String target = str(params, "target", "").trim();
            if (query.isEmpty()) {
                throw RpcException.invalidParams("query_required", "query is required");
            }
            if (query.equals("impact")) {
                return versioned(understandImpact(target), params);
            }
            if (query.equals("causality") || query.equals("why_state")) {
                return versioned(understandCausality(query, target), params);
            }
            throw RpcException.unsupported("unsupported_query", "understand query " + query);
        }

        Map<String, Object> understandImpact(String target) {
            List<String> affected = new ArrayList<>();
            String resolvedSymbol = null;
            String resolvedFile = null;
            String methodName = null;
            String className = null;
            Route route = blank(target) ? null : findRoute(target);
            if (route != null) {
                resolvedSymbol = route.handler;
                resolvedFile = route.rel;
                methodName = route.handler.substring(route.handler.indexOf('#') + 1);
                className = route.className;
            } else if (!blank(target) && target.contains("#")) {
                int hash = target.indexOf('#');
                String pathPart = target.substring(0, hash);
                String symbolPart = target.substring(hash + 1);
                try {
                    Path file = ws.resolve(pathPart);
                    if (Files.isRegularFile(file)) {
                        String text = new String(Files.readAllBytes(file), StandardCharsets.UTF_8);
                        FileModel fm = new FileModel(ws.relative(file), file, text);
                        scanBody(fm, 0, text.length(), 0, null);
                        Member member = resolveSymbol(fm, symbolPart);
                        if (member != null) {
                            resolvedSymbol = member.symbol();
                            resolvedFile = fm.rel;
                            methodName = member.name;
                            className = member.owner;
                        }
                    }
                } catch (RpcException | IOException ignored) {
                    // unresolvable is a legitimate answer (spec §4.2)
                }
            } else if (!blank(target)) {
                FileModel fm = findType(target);
                if (fm != null) {
                    String simple = simpleName(target);
                    for (Member type : fm.types) {
                        if (type.name.equals(simple)) {
                            resolvedSymbol = type.name;
                            resolvedFile = fm.rel;
                            className = type.name;
                            break;
                        }
                    }
                }
            }

            List<Object> references = new ArrayList<>();
            if (resolvedSymbol != null) {
                affected.add(resolvedSymbol);
                references = staticReferences(resolvedFile, className, methodName);
                for (Object reference : references) {
                    String symbol = String.valueOf(((Map<?, ?>) reference).get("symbol"));
                    if (!affected.contains(symbol)) {
                        affected.add(symbol);
                    }
                }
            }

            boolean resolved = resolvedSymbol != null;
            String risk = !resolved ? "UNKNOWN" : (references.isEmpty() ? "LOW" : "MEDIUM");
            String summary;
            if (!resolved) {
                summary = "Target \"" + target + "\" could not be resolved to a Spring route, handler or type in "
                        + ws.root + "; no impact evidence is claimed.";
            } else {
                summary = "Static reverse-dependency scan of " + index().files.size() + " Java files: "
                        + references.size() + " referencing site(s) found for " + resolvedSymbol
                        + " (" + resolvedFile + "). Provenance is static; no runtime traces exist in this sidecar.";
            }
            Map<String, Object> impact = map(
                    "target", target,
                    "affectedSymbols", new ArrayList<Object>(affected),
                    "references", references,
                    "breakingRisk", risk,
                    "summary", summary,
                    "observed", false,
                    "evidence", map("provenance", "static", "sourceAdapter", NAME,
                            "confidence", resolved ? "probable" : "unknown"));
            return map("query", "impact", "target", target, "impact", impact);
        }

        List<Object> staticReferences(String declaringFile, String className, String methodName) {
            List<Object> references = new ArrayList<>();
            if (className == null && methodName == null) {
                return references;
            }
            Set<String> seen = new LinkedHashSet<>();
            for (FileModel fm : index().files) {
                if (fm.rel.equals(declaringFile)) {
                    continue;
                }
                String mask = new String(fm.mask);
                int firstTypeStart = fm.types.isEmpty() ? Integer.MAX_VALUE : fm.types.get(0).startOffset;
                for (int i = 0; i < mask.length(); i++) {
                    if (!Character.isJavaIdentifierStart(mask.charAt(i))) {
                        continue;
                    }
                    int start = i;
                    while (i < mask.length() && Character.isJavaIdentifierPart(mask.charAt(i))) {
                        i++;
                    }
                    String ident = mask.substring(start, i);
                    boolean match;
                    if (className != null && ident.equals(className)) {
                        match = true;
                    } else if (methodName != null && ident.equals(methodName)) {
                        int after = i;
                        while (after < mask.length() && Character.isWhitespace(mask.charAt(after))) {
                            after++;
                        }
                        match = after < mask.length() && mask.charAt(after) == '(';
                    } else {
                        match = false;
                    }
                    if (!match || start < firstTypeStart) {
                        continue;
                    }
                    if (isDeclarationName(fm, start, ident)) {
                        continue; // a same-named handler declared elsewhere is not a reference
                    }
                    String symbol = enclosingSymbol(fm, start);
                    if (symbol == null || symbol.equals(declaringFile + "#" + methodName)) {
                        continue;
                    }
                    if (seen.add(symbol)) {
                        Map<String, Object> reference = map("symbol", symbol, "file", fm.rel,
                                "line", fm.source.lineOf(start));
                        references.add(reference);
                    }
                }
            }
            return references;
        }

        static boolean isDeclarationName(FileModel fm, int offset, String ident) {
            for (Member method : fm.methods) {
                if (!method.name.equals(ident) || method.parenOpen < 0) {
                    continue;
                }
                int nameAt = Math.max(method.declStart, method.parenOpen - method.name.length());
                if (offset >= nameAt && offset < method.parenOpen) {
                    return true;
                }
            }
            return false;
        }

        static String enclosingSymbol(FileModel fm, int offset) {            Member best = null;
            for (Member method : fm.methods) {
                if (method.startOffset <= offset && offset <= method.endOffset) {
                    if (best == null || (method.endOffset - method.startOffset) < (best.endOffset - best.startOffset)) {
                        best = method;
                    }
                }
            }
            if (best != null) {
                return best.symbol();
            }
            for (Member type : fm.types) {
                if (type.startOffset <= offset && offset <= type.endOffset) {
                    if (best == null || (type.endOffset - type.startOffset) < (best.endOffset - best.startOffset)) {
                        best = type;
                    }
                }
            }
            return best == null ? null : best.symbol();
        }

        Map<String, Object> understandCausality(String query, String target) {
            String normalized = query.equals("why_state") ? "why_state" : "causality";
            String[] endpoint = blank(target) ? null : endpointOf(target);
            String wantedMethod = endpoint == null || endpoint[0].isEmpty() ? null : endpoint[0];
            String wantedPath = endpoint == null ? null : endpoint[1];
            List<RequestTrace> matched = new ArrayList<>();
            for (RequestTrace trace : traceSnapshot()) {
                if (wantedPath != null) {
                    boolean methodOk = wantedMethod == null || trace.method.equalsIgnoreCase(wantedMethod);
                    boolean pathOk = trace.path.equals(wantedPath) || templateMatches(trace.route, wantedPath);
                    if (!methodOk || !pathOk) {
                        continue;
                    }
                } else if (!blank(target) && !trace.handler.equals(target.trim())) {
                    continue;
                }
                matched.add(trace);
            }
            if (matched.isEmpty()) {
                Map<String, Object> causality = map(
                        "target", target,
                        "observed", false,
                        "traceCount", 0,
                        "traceChain", new ArrayList<>(),
                        "rootCause", "unknown",
                        "note", opts.appUrl == null
                                ? "No live request trace exists: this sidecar was started without --app-url and runs "
                                        + "the static verification command instead of dispatching HTTP, so it records "
                                        + "nothing. Start it with --app-url pointing at the running application."
                                : "No request has been dispatched for this target yet: oumv/verify it first.",
                        "evidence", map("provenance", "runtime", "sourceAdapter", NAME, "confidence", "unknown"));
                return map("query", normalized, "target", target, "causality", causality);
            }
            RequestTrace latest = matched.get(matched.size() - 1);
            List<Object> chain = new ArrayList<>();
            chain.add(latest.method + " " + latest.path);
            if (!blank(latest.handler)) {
                chain.add(latest.handler);
            }
            String rootCause = "unknown";
            if (latest.statusCode >= 500) {
                rootCause = "the route answered HTTP " + latest.statusCode + "; no deeper cause was inferred";
            } else if (latest.statusCode == 0) {
                rootCause = "the dispatch failed before a response arrived";
            }
            Map<String, Object> causality = map(
                    "target", target,
                    "observed", true,
                    "traceCount", matched.size(),
                    "traceChain", chain,
                    "statusCode", latest.statusCode,
                    "latencyMs", latest.durationMs,
                    "rootCause", rootCause,
                    "note", "derived from " + matched.size() + " recorded dispatch(es) against " + opts.appUrl
                            + "; the sidecar observes the responses it produced, not ambient application traffic",
                    "evidence", map("provenance", "runtime", "sourceAdapter", NAME,
                            "confidence", latest.statusCode == 0 ? "inferred" : "confirmed"));
            return map("query", normalized, "target", target, "causality", causality);
        }

        // ---- verify

        Map<String, Object> verify(Map<String, Object> params) throws RpcException {
            Object requestedSandbox = params.get("sandbox");
            if (requestedSandbox instanceof Map && !opts.sandboxRollback) {
                // Advertised=false means the host has no rollback filter: a sandbox
                // request must be refused, never silently executed for real.
                throw RpcException.unsupported("capability_not_advertised",
                        "verify.sandboxRollback is not advertised; start the sidecar with --sandbox-rollback");
            }
            Map<String, Object> result = verifyInner(params);
            Object rawSandbox = params.get("sandbox");
            if (!(rawSandbox instanceof Map)) {
                return result;
            }
            // §4.5: the verdict is what the application's filter observed, never what
            // this sidecar assumes. A missing header is unverified, not verified.
            String verdict = lastRollbackVerdict.get();
            lastRollbackVerdict.remove();
            boolean verified = "verified".equals(verdict);
            result.put("rolledBack", verified);
            result.put("rollbackStatus", verified ? "verified" : ("not_applicable".equals(verdict) ? "not_applicable" : "unverified"));
            result.put("dbDiff", map("rollback", verified, "driver", "app-filter"));
            if (verified) {
                Object scopeRaw = result.get("scope");
                if (scopeRaw instanceof Map) {
                    @SuppressWarnings("unchecked")
                    Map<String, Object> scope = (Map<String, Object>) scopeRaw;
                    scope.put("notExecuted", without(scope.get("notExecuted"), "persistent database state"));
                    scope.put("notSupported", without(scope.get("notSupported"), "rollback"));
                }
            }
            return result;
        }

        @SuppressWarnings("unchecked")
        private List<Object> without(Object raw, String item) {
            List<Object> out = new ArrayList<>();
            if (raw instanceof List) {
                for (Object entry : (List<Object>) raw) {
                    if (!item.equals(entry)) {
                        out.add(entry);
                    }
                }
            }
            return out;
        }

        Map<String, Object> verifyInner(Map<String, Object> params) throws RpcException {
            String target = str(params, "target");
            if (blank(target)) {
                throw RpcException.invalidParams("target_required", "target is required for oumv/verify");
            }
            // §4.5: the write happens on the application's transaction, so the probe is
            // dispatched dry and the verdict comes back in a response header.
            Object rawSandbox = params.get("sandbox");
            boolean sandboxRequested = false;
            if (rawSandbox instanceof Map) {
                Object sandboxMode = ((Map<?, ?>) rawSandbox).get("mode");
                if (sandboxMode instanceof String && !blank((String) sandboxMode)) {
                    if (!"rollback".equals(sandboxMode)) {
                        throw RpcException.unsupported(
                                "unsupported_sandbox_mode",
                                "only sandbox.mode=rollback is supported");
                    }
                    sandboxRequested = true;
                }
            }
            Object rawSteps = params.get("steps");
            if (rawSteps instanceof List && !((List<?>) rawSteps).isEmpty()) {
                List<?> steps = (List<?>) rawSteps;
                if (sandboxRequested && steps.size() > 1 && opts.appUrl != null) {
                    ProbeRun batchProbe = dispatchProbe("POST /__oumv/sandbox-batch", true);
                    if (batchProbe == null || batchProbe.statusCode == 404 || batchProbe.statusCode == 405) {
                        throw new RpcException(-32006,
                                "UNSUPPORTED_CAPABILITY: multi-step sandbox rollback requires POST /__oumv/sandbox-batch in OumvSandboxFilter",
                                map("reason", "multi_step_sandbox_unsupported"));
                    }
                }
                List<Object> results = new ArrayList<>();
                double total = 0;
                boolean allPassed = true;
                boolean stepAsserted = false;
                ProbeRun last = null;
                for (int index = 0; index < steps.size(); index++) {
                    Object raw = steps.get(index);
                    Map<?, ?> step = raw instanceof Map ? (Map<?, ?>) raw : Collections.emptyMap();
                    String stepTarget = step.get("target") instanceof String ? (String) step.get("target") : target;
                    String action = step.get("action") instanceof String ? (String) step.get("action") : "";
                    ProbeRun probe = dispatchProbe(stepTarget, sandboxRequested);
                    if (probe != null) {
                        total += probe.durationMs;
                        allPassed = allPassed && probe.passed;
                        last = probe;
                        Map<String, Object> dispatched = map(
                                "target", stepTarget,
                                "action", action,
                                "statusCode", probe.statusCode,
                                "status", probe.passed ? "passed" : "failed",
                                "responseBody", probe.body);
                        stepAsserted |= foldExpect(dispatched, step.get("expect"), probe).equals("failed");
                        results.add(dispatched);
                        continue;
                    }
                    VerifyRun run = runVerify(stepTarget, action);
                    total += run.durationMs;
                    allPassed = allPassed && run.passed;
                    last = null;
                    Map<String, Object> checkedStep = map(
                            "target", stepTarget,
                            "action", action,
                            "statusCode", 0,
                            "status", run.passed ? "passed" : "failed",
                            "responseBody", run.output);
                    foldExpect(checkedStep, step.get("expect"), null);
                    results.add(checkedStep);
                }
                Map<String, Object> timings = map(
                        "t_action_ms", total, "t_schema_ms", 0.0, "t_propagation_ms", 0.0,
                        "t_dom_ms", 0.0, "t_total_ms", total);
                Map<String, Object> verdict = map(
                        "status", allPassed ? "passed" : "failed",
                        "target", target,
                        "statusCode", last == null ? 0 : last.statusCode,
                        "steps", results,
                        "diff", map("stepCount", results.size(), "dispatch", opts.appUrl == null ? "none" : "http",
                                "note", opts.appUrl == null
                                        ? "each step ran the static verification command independently; "
                                                + "no application instance exists"
                                        : "each endpoint step dispatched to " + opts.appUrl + " and was recorded as an L4 trace"),
                        "timings", timings,
                        "durationMs", total,
                        "scope", verifyScope(results.size(), opts.appUrl != null));
                // The request-level expect describes the response the scenario ends with.
                foldExpect(verdict, params.get("expect"), last);
                if (stepAsserted) {
                    verdict.put("transportStatus", allPassed ? "passed" : "failed");
                    verdict.put("assertionStatus", "failed");
                    verdict.put("status", "failed");
                }
                return verdict;
            }
            String action = str(params, "action", "");
            ProbeRun probe = dispatchProbe(target, sandboxRequested);
            if (probe != null) {
                Map<String, Object> diff = map(
                        "dispatch", "http",
                        "url", probe.url,
                        "route", probe.route,
                        "handler", probe.handler,
                        "statusCode", probe.statusCode,
                        "output", probe.body);
                Map<String, Object> timings = map(
                        "t_action_ms", probe.durationMs, "t_schema_ms", 0.0, "t_propagation_ms", 0.0,
                        "t_dom_ms", 0.0, "t_total_ms", probe.durationMs);
                Map<String, Object> verdict = map(
                        "status", probe.passed ? "passed" : "failed",
                        "target", target,
                        "action", action,
                        "statusCode", probe.statusCode,
                        "diff", diff,
                        "timings", timings,
                        "durationMs", probe.durationMs,
                        "scope", verifyScope(1, true));
                foldExpect(verdict, params.get("expect"), probe);
                return verdict;
            }
            VerifyRun run = runVerify(target, action);
            Map<String, Object> diff = map(
                    "verifiedFile", run.file == null ? "" : run.file,
                    "verifyCommand", run.command,
                    "exitCode", run.exitCode,
                    "output", run.output,
                    "dispatch", "none");
            if (params.containsKey("payload")) {
                diff.put("payloadIgnored", true);
            }
            Map<String, Object> timings = map(
                    "t_action_ms", run.durationMs, "t_schema_ms", 0.0, "t_propagation_ms", 0.0,
                    "t_dom_ms", 0.0, "t_total_ms", run.durationMs);
            Map<String, Object> verdict = map(
                    "status", run.passed ? "passed" : "failed",
                    "target", target,
                    "action", action,
                    "statusCode", 0,
                    "diff", diff,
                    "timings", timings,
                    "durationMs", run.durationMs,
                    "scope", verifyScope(1, false));
            foldExpect(verdict, params.get("expect"), null);
            return verdict;
        }

        /** A path the response does not have, as opposed to a JSON null. */
        private static final Object ABSENT = new Object();

        /**
         * Evaluates {@code expect} against a dispatched response and folds the outcome into
         * the verdict. Without a response ({@code probe == null}), or with assertion kinds
         * this sidecar does not run (state, sqlInvariants), the answer is not_checked.
         */
        static String foldExpect(Map<String, Object> verdict, Object rawExpect, ProbeRun probe) {
            if (!(rawExpect instanceof Map<?, ?> expect) || expect.isEmpty()) {
                return "not_checked";
            }
            List<Object> mismatches = new ArrayList<>();
            if (probe != null) {
                Object body;
                try {
                    body = Json.parse(probe.fullBody);
                } catch (Json.ParseException err) {
                    body = probe.fullBody;
                }
                Object status = expect.get("statusCode");
                if (status != null) {
                    boolean many = status instanceof List;
                    assertValue(mismatches, "statusCode", many ? "in" : "eq", (long) probe.statusCode, status);
                }
                if (expect.get("fields") instanceof Map<?, ?> fields) {
                    for (Map.Entry<?, ?> field : fields.entrySet()) {
                        String path = String.valueOf(field.getKey());
                        assertValue(mismatches, path, "eq", resolveJsonPath(body, path), field.getValue());
                    }
                }
                if (expect.get("predicates") instanceof List<?> predicates) {
                    for (Object raw : predicates) {
                        Map<?, ?> predicate = raw instanceof Map<?, ?> value ? value : Collections.emptyMap();
                        String path = predicate.get("path") == null ? "" : String.valueOf(predicate.get("path"));
                        String op = predicate.get("op") == null ? "eq" : String.valueOf(predicate.get("op"));
                        assertValue(mismatches, path, op, resolveJsonPath(body, path), predicate.get("value"));
                    }
                }
            }
            boolean unchecked = probe == null || isPresent(expect.get("state")) || isPresent(expect.get("sqlInvariants"));
            String status = !mismatches.isEmpty() ? "failed" : unchecked ? "not_checked" : "passed";
            verdict.put("transportStatus", verdict.get("status"));
            verdict.put("assertionStatus", status);
            if (!mismatches.isEmpty()) {
                verdict.put("assertionMismatches", mismatches);
                verdict.put("status", "failed");
            }
            return status;
        }

        private static boolean isPresent(Object value) {
            return value instanceof Map<?, ?> object ? !object.isEmpty()
                    : value instanceof List<?> list ? !list.isEmpty() : value != null;
        }

        private static void assertValue(List<Object> mismatches, String path, String op, Object actual, Object expected) {
            if (!predicateHolds(op, actual, expected)) {
                mismatches.add(map("path", path, "op", op, "expected", expected,
                        "received", actual == ABSENT ? null : actual,
                        "message", "expected " + path + " " + op + " " + Json.stringify(expected)));
            }
        }

        private static boolean predicateHolds(String op, Object actual, Object expected) {
            if (op.equals("exists")) {
                return (actual != ABSENT) == !Boolean.FALSE.equals(expected);
            }
            if (actual == ABSENT) {
                return op.equals("neq");
            }
            switch (op) {
                case "eq":
                    return jsonEquals(actual, expected);
                case "neq":
                    return !jsonEquals(actual, expected);
                case "in":
                    return expected instanceof List<?> allowed && allowed.stream().anyMatch(item -> jsonEquals(actual, item));
                case "contains":
                    return actual instanceof List<?> items ? items.stream().anyMatch(item -> jsonEquals(item, expected))
                            : actual instanceof String text && expected instanceof String part && text.contains(part);
                case "regex":
                    try {
                        return java.util.regex.Pattern.compile(String.valueOf(expected))
                                .matcher(String.valueOf(actual)).find();
                    } catch (java.util.regex.PatternSyntaxException err) {
                        return false;
                    }
                case "type":
                    return String.valueOf(expected).equals(jsonType(actual))
                            || "integer".equals(expected) && (actual instanceof Long || actual instanceof Integer);
                case "gt":
                case "gte":
                case "lt":
                case "lte":
                    if (!(actual instanceof Number left) || !(expected instanceof Number right)) {
                        return false;
                    }
                    int order = Double.compare(left.doubleValue(), right.doubleValue());
                    return op.equals("gt") ? order > 0 : op.equals("gte") ? order >= 0
                            : op.equals("lt") ? order < 0 : order <= 0;
                default:
                    return false;
            }
        }

        private static boolean jsonEquals(Object left, Object right) {
            if (left instanceof Number a && right instanceof Number b) {
                return a.doubleValue() == b.doubleValue();
            }
            return canonicalJson(left).equals(canonicalJson(right));
        }

        private static String jsonType(Object value) {
            return value == null ? "null" : value instanceof Boolean ? "boolean" : value instanceof Number ? "number"
                    : value instanceof String ? "string" : value instanceof List ? "array" : "object";
        }

        /** {@code $.a.b[0].c} over parsed JSON; {@link #ABSENT} when a segment is missing. */
        private static Object resolveJsonPath(Object root, String path) {
            Object current = root;
            String trimmed = path.trim();
            String relative = trimmed.startsWith("$") ? trimmed.substring(1) : trimmed;
            for (String token : relative.split("[.\\[\\]]+")) {
                if (token.isEmpty()) {
                    continue;
                }
                if (current instanceof Map<?, ?> object && object.containsKey(token)) {
                    current = object.get(token);
                } else if (current instanceof List<?> list && token.matches("\\d{1,9}")
                        && Integer.parseInt(token) < list.size()) {
                    current = list.get(Integer.parseInt(token));
                } else {
                    return ABSENT;
                }
            }
            return current;
        }

        Map<String, Object> verifyScope(int steps, boolean dispatched) {
            List<Object> checked = new ArrayList<>();
            checked.add(dispatched
                    ? "HTTP dispatch of the requested route target to " + opts.appUrl
                    : "static verification command executed with the JDK (default: javac {file})");
            if (steps > 1) {
                checked.add("ordered multi-step run (" + steps + " steps)");
            }
            List<Object> notExecuted = new ArrayList<>(Arrays.asList(
                    dispatched ? "Spring ApplicationContext startup (the sidecar talks to the running app)"
                               : "HTTP dispatch of the requested route target",
                    "real network calls beyond the configured app URL",
                    dispatched ? "persistent database state written by the probe" : "persistent database state",
                    "shared state between multi-step calls (no application instance exists)"));
            List<Object> notSupported = new ArrayList<>(Arrays.asList(
                    "browser/DOM assertions",
                    dispatched ? "in-process handler execution" : "in-process handler execution",
                    "rollback"));
            return map("dispatch", dispatched ? "http-loopback" : "in-process",
                    "checked", checked, "notExecuted", notExecuted, "notSupported", notSupported);
        }

        /** One real HTTP dispatch against the running application (the L4 evidence). */
        /** Verdict reported by the app's dry-run filter for the probe on this thread.
         *  The dispatcher runs verify on a small pool, so a shared field leaked one
         *  request's verdict into another's. */
        final ThreadLocal<String> lastRollbackVerdict = ThreadLocal.withInitial(() -> "");

        static final class ProbeRun {
            boolean passed;
            int statusCode;
            double durationMs;
            String body = "";
            /** The untruncated response, which `expect` is evaluated against. */
            String fullBody = "";
            String url = "";
            String route = "";
            String handler = "";
        }

        /**
         * §4.5 dispatch: when {@code --app-url} is configured and the target resolves
         * to an endpoint, the request really executes against the application and the
         * response is recorded as an L4 trace. Returns null for a symbol/file target,
         * which keeps the static verification command.
         */
        ProbeRun dispatchProbe(String target) {
            return dispatchProbe(target, false);
        }

        ProbeRun dispatchProbe(String target, boolean dryRun) {
            if (opts.appUrl == null || blank(target)) {
                return null;
            }
            String[] endpoint = endpointOf(target);
            if (endpoint == null) {
                return null;
            }
            String method = endpoint[0] == null || endpoint[0].isEmpty()
                    ? "GET" : endpoint[0].toUpperCase(Locale.ROOT);
            String path = endpoint[1] == null || endpoint[1].isEmpty() ? "/" : endpoint[1];
            Route route = findRoute(target);
            ProbeRun run = new ProbeRun();
            run.route = route == null ? path : route.path;
            run.handler = route == null ? "" : route.handler;
            run.url = opts.appUrl + path;
            long started = System.nanoTime();
            try {
                HttpClient client = HttpClient.newBuilder()
                        .connectTimeout(java.time.Duration.ofSeconds(10))
                        .build();
                HttpRequest.Builder builder = HttpRequest.newBuilder(URI.create(run.url))
                        .timeout(java.time.Duration.ofMillis(opts.verifyTimeoutMs))
                        .header("Accept", "application/json")
                        .header("X-TokenSafe-Probe", "oumv-verify");
                if (dryRun) {
                    builder.header("X-TokenSafe-Dry-Run", "1")
                            .header("X-TokenSafe-Probe-Id", "oumv-verify-" + Math.abs(target.hashCode()));
                }
                if (method.equals("GET") || method.equals("HEAD") || method.equals("DELETE")) {
                    builder.method(method, HttpRequest.BodyPublishers.noBody());
                } else {
                    builder.method(method, HttpRequest.BodyPublishers.ofString("{}"))
                            .header("Content-Type", "application/json");
                }
                HttpResponse<String> response = client.send(builder.build(), HttpResponse.BodyHandlers.ofString());
                if (dryRun) {
                    lastRollbackVerdict.set(response.headers()
                            .firstValue("X-TokenSafe-Rollback").orElse(""));
                }
                run.statusCode = response.statusCode();
                run.fullBody = response.body() == null ? "" : response.body();
                run.body = truncate(run.fullBody, 4000);
                run.passed = run.statusCode >= 200 && run.statusCode < 400;
            } catch (InterruptedException err) {
                Thread.currentThread().interrupt();
                run.body = "dispatch interrupted: " + err.getMessage();
            } catch (Exception err) {
                run.body = err.getClass().getSimpleName() + ": " + err.getMessage();
            } finally {
                run.durationMs = (System.nanoTime() - started) / 1_000_000.0;
            }
            recordTrace(new RequestTrace(method, path, run.route, run.handler, run.statusCode,
                    run.durationMs, DateTimeFormatter.ISO_INSTANT.format(Instant.now())));
            return run;
        }

        static final class VerifyRun {
            boolean passed;
            int exitCode;
            double durationMs;
            String output = "";
            String file;
            String command = "";
        }

        VerifyRun runVerify(String target, String action) throws RpcException {
            long started = System.nanoTime();
            Path file = resolveVerifyFile(target);
            String command = opts.verifyCmd.replace("{file}", shellQuote(file.toString()));
            VerifyRun run = new VerifyRun();
            run.file = file.toString();
            run.command = command;
            Process process = null;
            try {
                ProcessBuilder builder = new ProcessBuilder("/bin/sh", "-c", command);
                builder.directory(ws.root.toFile());
                builder.redirectErrorStream(true);
                process = builder.start();
                final int maxCaptureBytes = 200_000;
                final ByteArrayOutputStream buffer = new ByteArrayOutputStream();
                final InputStream stream = process.getInputStream();
                Thread drainer = new Thread(() -> {
                    byte[] chunk = new byte[8192];
                    try {
                        int read;
                        while ((read = stream.read(chunk)) >= 0) {
                            synchronized (buffer) {
                                int remaining = maxCaptureBytes - buffer.size();
                                if (remaining > 0) {
                                    buffer.write(chunk, 0, Math.min(read, remaining));
                                }
                            }
                        }
                    } catch (IOException ignored) {
                        // Stream closed when process exits or is forcibly destroyed.
                    }
                }, NAME + "-verify-drain");
                drainer.setDaemon(true);
                drainer.start();
                long timeoutMs = Math.max(1000L, opts.verifyTimeoutMs);
                boolean finished = process.waitFor(timeoutMs, TimeUnit.MILLISECONDS);
                if (!finished) {
                    process.destroyForcibly();
                    process.waitFor(500, TimeUnit.MILLISECONDS);
                }
                drainer.join(500);
                if (!finished) {
                    run.passed = false;
                    run.exitCode = -1;
                    run.output = "verification timed out after " + opts.verifyTimeoutMs + " ms";
                } else {
                    run.exitCode = process.exitValue();
                    run.passed = run.exitCode == 0;
                    String captured;
                    synchronized (buffer) {
                        captured = buffer.toString(StandardCharsets.UTF_8);
                    }
                    run.output = truncate(captured, 4000);
                }
            } catch (IOException err) {
                throw RpcException.runtimeUnavailable("verify_command_failed",
                        "cannot execute verification command: " + err.getMessage());
            } catch (InterruptedException err) {
                Thread.currentThread().interrupt();
                throw RpcException.internal("verification interrupted");
            } finally {
                if (process != null && process.isAlive()) {
                    process.destroyForcibly();
                }
            }
            run.durationMs = (System.nanoTime() - started) / 1_000_000.0;
            return run;
        }

        static String truncate(String text, int max) {
            return text.length() <= max ? text : text.substring(0, max) + "\n… [truncated]";
        }

        static String shellQuote(String value) {
            return "'" + value.replace("'", "'\\''") + "'";
        }

        Path resolveVerifyFile(String target) throws RpcException {
            if (!blank(opts.verifyFile)) {
                Path configured = Paths.get(opts.verifyFile);
                if (!configured.isAbsolute()) {
                    configured = ws.root.resolve(configured);
                }
                configured = configured.normalize();
                if (!Files.isRegularFile(configured)) {
                    throw RpcException.runtimeUnavailable("verify_file_missing",
                            "configured --verify-file does not exist: " + configured);
                }
                return configured;
            }
            String t = target.trim();
            String candidate = null;
            if (t.contains("#") && !t.substring(t.indexOf('#') + 1).contains("/")) {
                candidate = t.substring(0, t.indexOf('#'));
            } else {
                String[] endpoint = endpointOf(t);
                if (endpoint != null) {
                    Route route = findRoute(t);
                    if (route != null) {
                        return ws.root.resolve(route.rel);
                    }
                    throw RpcException.runtimeUnavailable("verify_target_unresolved",
                            "no Spring route matches verify target " + t
                                    + "; pass --verify-file to name the file to check");
                }
                candidate = t;
            }
            Path path = Paths.get(candidate);
            if (!path.isAbsolute()) {
                path = ws.root.resolve(path);
            }
            if (Files.isRegularFile(path.normalize())) {
                return path.normalize();
            }
            throw RpcException.runtimeUnavailable("verify_target_unresolved",
                    "cannot resolve verify target " + target + " to a file; pass --verify-file");
        }

        // ---- dispatch

        Map<String, Object> dispatch(String method, Map<String, Object> params) throws RpcException {
            return dispatch(method, params, null);
        }

        Map<String, Object> dispatch(String method, Map<String, Object> params, Runnable onStarted) throws RpcException {
            // §8.5 (revision v1.11): a read-only deployment has no handler for the
            // writing surface at all, so the answer is METHOD_NOT_FOUND whatever the
            // session state is — never a policy refusal of a handler that exists.
            if (opts.readOnly && Arrays.asList("oumv/applyEdit", "oumv/previewEdit", "oumv/verify", "oumv/build")
                    .contains(method)) {
                throw new RpcException(-32601, "METHOD_NOT_FOUND: unknown method " + method,
                        map("reason", "method_not_found", "method", method));
            }
            switch (method) {
                case "oumv/handshake":
                    return handshake(params);
                case "oumv/disconnect":
                    return disconnect(params);
                default:
                    break;
            }
            requireSession(params);
            String requestId = str(params, "requestId", "").trim();
            CancelToken tracked = null;
            if (!blank(requestId) && !"oumv/cancel".equals(method)) {
                tracked = new CancelToken();
                cancellations.put(requestId, tracked);
                lastRequestId = requestId;
            }
            // §3: the request is now addressable; a cancel waiting behind this
            // frame may run concurrently with it from here on.
            if (onStarted != null) {
                onStarted.run();
            }
            try {
                switch (method) {
                    case "oumv/observe":
                        return observe(params);
                    case "oumv/getSource":
                        return getSource(params);
                    case "oumv/applyEdit":
                        return applyEditIdempotent(params);
                    case "oumv/previewEdit":
                        return previewEditIdempotent(params);
                    case "oumv/index":
                        return indexSymbols(params);
                    case "oumv/build":
                        return build(params);
                    case "oumv/query":
                        return query(params);
                    case "oumv/cancel":
                        return cancel(params);
                    case "oumv/verify":
                        return verify(params);
                    case "oumv/understand":
                        return understand(params);
                    default:
                        throw new RpcException(-32601, "METHOD_NOT_FOUND: unknown method " + method,
                                map("reason", "method_not_found", "method", method));
                }
            } finally {
                if (tracked != null) {
                    cancellations.remove(requestId);
                    finishedRequests.put(requestId, System.currentTimeMillis());
                }
            }
        }

        // ---- JSON-RPC

        static Map<String, Object> errorResponse(Object id, int code, String message, Map<String, Object> data) {
            Map<String, Object> error = map("code", code, "message", message);
            if (data != null) {
                error.put("data", data);
            }
            return map("jsonrpc", "2.0", "id", id, "error", error);
        }

        /** Handles one JSON body (object or batch) and returns the response payload. */
        Object handleBody(String body) {
            return handleBody(body, null);
        }

        /**
         * Variant for a transport that keeps reading while a request runs:
         * {@code onStarted} fires once the request is registered and a cancel can
         * reach it. It fires exactly once, including on parse/validation failures.
         */
        Object handleBody(String body, Runnable onStarted) {
            Runnable start = once(onStarted);
            try {
                Object parsed;
                try {
                    parsed = Json.parse(body);
                } catch (Json.ParseException err) {
                    return errorResponse(null, -32700, "PARSE_ERROR: " + err.getMessage(),
                            map("reason", "parse_error"));
                }
                if (parsed instanceof List) {
                    List<?> batch = (List<?>) parsed;
                    if (batch.isEmpty()) {
                        return errorResponse(null, -32600, "INVALID_REQUEST: empty batch", map("reason", "empty_batch"));
                    }
                    List<Object> responses = new ArrayList<>();
                    for (Object item : batch) {
                        if (!(item instanceof Map)) {
                            responses.add(errorResponse(null, -32600, "INVALID_REQUEST: batch entry is not an object",
                                    map("reason", "invalid_request")));
                            continue;
                        }
                        Map<String, Object> response = handleOne(castMap(item), start);
                        if (response != null) {
                            responses.add(response);
                        }
                    }
                    return responses.isEmpty() ? null : responses;
                }
                if (parsed instanceof Map) {
                    return handleOne(castMap(parsed), start);
                }
                return errorResponse(null, -32600, "INVALID_REQUEST: body must be an object or array",
                        map("reason", "invalid_request"));
            } finally {
                fire(start);
            }
        }

        /** Wraps a hook so it runs at most once; null stays null. */
        static Runnable once(Runnable action) {
            if (action == null) {
                return null;
            }
            AtomicBoolean fired = new AtomicBoolean();
            return () -> {
                if (fired.compareAndSet(false, true)) {
                    action.run();
                }
            };
        }

        static void fire(Runnable start) {
            if (start != null) {
                start.run();
            }
        }

        @SuppressWarnings("unchecked")
        static Map<String, Object> castMap(Object value) {
            return (Map<String, Object>) value;
        }

        @SuppressWarnings("unchecked")
        Map<String, Object> handleOne(Map<String, Object> request) {
            return handleOne(request, null);
        }

        @SuppressWarnings("unchecked")
        Map<String, Object> handleOne(Map<String, Object> request, Runnable onStarted) {
            Runnable start = once(onStarted);
            try {
                boolean notification = !request.containsKey("id");
                Object id = request.get("id");
                if (id != null && !(id instanceof String) && !(id instanceof Number)) {
                    return notification ? null : errorResponse(null, -32600,
                            "INVALID_REQUEST: id must be a string, number or null", map("reason", "invalid_request"));
                }
                Object jsonrpc = request.get("jsonrpc");
                if (jsonrpc != null && !"2.0".equals(jsonrpc)) {
                    return notification ? null : errorResponse(id, -32600,
                            "INVALID_REQUEST: jsonrpc must be \"2.0\"", map("reason", "invalid_request"));
                }
                Object rawMethod = request.get("method");
                if (!(rawMethod instanceof String) || blank((String) rawMethod)) {
                    return notification ? null : errorResponse(id, -32600,
                            "INVALID_REQUEST: method is required", map("reason", "invalid_request"));
                }
                String method = (String) rawMethod;
                Object rawParams = request.get("params");
                Map<String, Object> params = new LinkedHashMap<>();
                if (rawParams instanceof Map) {
                    for (Map.Entry<String, Object> entry : ((Map<String, Object>) rawParams).entrySet()) {
                        params.put(entry.getKey(), entry.getValue());
                    }
                } else if (request.containsKey("params")) {
                    return notification ? null : errorResponse(id, -32602,
                            "INVALID_PARAMS: params must be an object", map("reason", "invalid_params"));
                }
                try {
                    Map<String, Object> result = dispatch(method, params, start);
                    return notification ? null : map("jsonrpc", "2.0", "id", id, "result", result);
                } catch (RpcException err) {
                    return notification ? null : errorResponse(id, err.code, err.getMessage(), err.data);
                } catch (StackOverflowError err) {
                    noteInternalError();
                    return notification ? null : errorResponse(id, -32603,
                            "INTERNAL_ERROR: stack overflow while handling " + method, map("reason", "internal_error"));
                } catch (RuntimeException err) {
                    noteInternalError();
                    System.err.println("[oumv-java-spring] internal error in " + method + ": " + err);
                    err.printStackTrace(System.err);
                    return notification ? null : errorResponse(id, -32603,
                            "INTERNAL_ERROR: " + err.getClass().getSimpleName() + ": " + err.getMessage(),
                            map("reason", "internal_error"));
                }
            } finally {
                fire(start);
            }
        }

        // ---- transports

        void runStdio() {
            System.err.println("[" + NAME + "] " + VERSION + " stdio root=" + ws.root
                    + " levels=" + String.join(",", observeLevels()) + " (no descriptor in stdio mode)");
            BufferedReader reader = new BufferedReader(
                    new InputStreamReader(System.in, StandardCharsets.UTF_8));
            PrintStream out = new PrintStream(
                    new BufferedOutputStream(new FileOutputStream(FileDescriptor.out), 1 << 16),
                    false, StandardCharsets.UTF_8);
            Object writeLock = new Object();
            // Non-cancel frames run on one thread, preserving arrival order. A cancel
            // runs on another as soon as the frame it follows has registered: a stdio
            // loop that dispatched inline could never interrupt the build it names.
            ExecutorService serial = Executors.newSingleThreadExecutor(runnable -> {
                Thread thread = new Thread(runnable, NAME + "-stdio");
                thread.setDaemon(true);
                return thread;
            });
            ExecutorService concurrent = Executors.newCachedThreadPool(runnable -> {
                Thread thread = new Thread(runnable, NAME + "-stdio-cancel");
                thread.setDaemon(true);
                return thread;
            });
            AtomicReference<CountDownLatch> lastStarted = new AtomicReference<>(new CountDownLatch(0));
            try {
                String line;
                while ((line = reader.readLine()) != null) {
                    if (line.trim().isEmpty()) {
                        continue;
                    }
                    String frame = line;
                    if (isCancelLine(frame)) {
                        CountDownLatch wait = lastStarted.get();
                        concurrent.submit(() -> {
                            try {
                                wait.await();
                            } catch (InterruptedException err) {
                                Thread.currentThread().interrupt();
                                return;
                            }
                            writeStdio(out, writeLock, handleBody(frame));
                        });
                        continue;
                    }
                    CountDownLatch started = new CountDownLatch(1);
                    lastStarted.set(started);
                    serial.submit(() -> writeStdio(out, writeLock, handleBody(frame, started::countDown)));
                }
            } catch (IOException err) {
                System.err.println("[" + NAME + "] stdio read error: " + err.getMessage());
            } finally {
                serial.shutdown();
                try {
                    if (!serial.awaitTermination(10, TimeUnit.MINUTES)) {
                        serial.shutdownNow();
                    }
                } catch (InterruptedException err) {
                    Thread.currentThread().interrupt();
                    serial.shutdownNow();
                }
                concurrent.shutdownNow();
                closeDbConnection();
                out.flush();
            }
        }

        /** True when a stdio frame is an oumv/cancel (a batch is never a bypass). */
        static boolean isCancelLine(String line) {
            try {
                Object parsed = Json.parse(line);
                if (parsed instanceof Map<?, ?>) {
                    return "oumv/cancel".equals(((Map<?, ?>) parsed).get("method"));
                }
            } catch (Exception ignored) {
                // A malformed line is answered by handleBody, not treated as cancel.
            }
            return false;
        }

        static void writeStdio(PrintStream out, Object writeLock, Object response) {
            if (response == null) {
                return;
            }
            String encoded = Json.stringify(response);
            synchronized (writeLock) {
                out.println(encoded);
                out.flush();
            }
        }

        void runHttp() throws IOException {
            HttpServer server = HttpServer.create(new InetSocketAddress(opts.host, opts.port), 0);
            server.createContext("/__oumv/rpc", this::handleHttpRpc);
            server.createContext("/__oumv/health", this::handleHttpHealth);
            server.createContext("/", exchange -> {
                byte[] body = Json.stringify(errorResponse(null, -32600, "INVALID_REQUEST: unknown path",
                        map("reason", "unknown_path"))).getBytes(StandardCharsets.UTF_8);
                send(exchange, 404, body);
            });
            server.setExecutor(Executors.newFixedThreadPool(4));
            server.start();
            int port = server.getAddress().getPort();
            String publicHost = opts.host.equals("0.0.0.0") || opts.host.equals("::") ? "127.0.0.1" : opts.host;
            String url = "http://" + publicHost + ":" + port + "/__oumv/rpc";
            System.err.println("[" + NAME + "] " + VERSION + " root=" + ws.root + " url=" + url
                    + " levels=" + String.join(",", observeLevels())
                    + (opts.appUrl == null ? "" : " app=" + opts.appUrl));
            if (opts.descriptor) {
                try {
                    descriptorFile = writeDescriptor(url);
                    System.err.println("[" + NAME + "] descriptor=" + descriptorFile);
                } catch (IOException err) {
                    System.err.println("[" + NAME + "] descriptor write failed: " + err.getMessage());
                }
            }
            Runtime.getRuntime().addShutdownHook(new Thread(() -> {
                server.stop(0);
                closeDbConnection();
                deleteDescriptor();
            }, NAME + "-shutdown"));
        }

        void handleHttpRpc(HttpExchange exchange) throws IOException {
            try {
                String path = exchange.getRequestURI().getPath();
                if (!"/__oumv/rpc".equals(path)) {
                    send(exchange, 404, Json.stringify(errorResponse(null, -32600,
                            "INVALID_REQUEST: unknown path", map("reason", "unknown_path")))
                            .getBytes(StandardCharsets.UTF_8));
                    return;
                }
                // Cross-site guard before anything else, preflight included: a refused
                // Origin/Host gets a 403 with no CORS headers at all.
                if (!admitCrossSite(exchange)) {
                    return;
                }
                String httpMethod = exchange.getRequestMethod();
                if ("OPTIONS".equalsIgnoreCase(httpMethod)) {
                    Headers headers = exchange.getResponseHeaders();
                    headers.set("Allow", "POST, OPTIONS");
                    headers.set("Access-Control-Allow-Headers", "Content-Type, X-OUMV-Auth-Token, X-OUMV-Session-Token, Authorization");
                    headers.set("Access-Control-Allow-Methods", "POST, OPTIONS");
                    exchange.sendResponseHeaders(204, -1);
                    return;
                }
                if (!"POST".equalsIgnoreCase(httpMethod)) {
                    Headers headers = exchange.getResponseHeaders();
                    headers.set("Allow", "POST, OPTIONS");
                    send(exchange, 405, Json.stringify(errorResponse(null, -32600,
                            "INVALID_REQUEST: only POST is supported", map("reason", "method_not_allowed")))
                            .getBytes(StandardCharsets.UTF_8));
                    return;
                }
                // §12: authenticate / enforce loopback peer BEFORE inspecting Content-Type
                // so unauthenticated non-JSON probes get 401/403, not 415.
                if (!blank(opts.token)) {
                    if (!authorized(exchange)) {
                        send(exchange, 401, Json.stringify(errorResponse(null, -32007,
                                "PERMISSION_DENIED: missing or invalid session token",
                                map("reason", "unauthorized"))).getBytes(StandardCharsets.UTF_8));
                        return;
                    }
                } else if (!isLoopbackPeer(exchange)) {
                    // §12: a token authenticates a remote peer; without one the TCP
                    // peer itself must be loopback. Host is spoofable behind a proxy,
                    // the socket peer is not.
                    send(exchange, 403, Json.stringify(errorResponse(null, -32007,
                            "PERMISSION_DENIED: a non-loopback peer requires --token",
                            map("reason", "token_required_non_loopback"))).getBytes(StandardCharsets.UTF_8));
                    return;
                }
                String contentType = exchange.getRequestHeaders().getFirst("Content-Type");
                String mediaType = "";
                if (contentType != null) {
                    int semi = contentType.indexOf(';');
                    mediaType = (semi >= 0 ? contentType.substring(0, semi) : contentType)
                            .trim().toLowerCase(Locale.ROOT);
                }
                if (!"application/json".equals(mediaType)) {
                    send(exchange, 415, Json.stringify(errorResponse(null, -32600,
                            "INVALID_REQUEST: Content-Type must be application/json",
                            map("reason", "unsupported_content_type"))).getBytes(StandardCharsets.UTF_8));
                    return;
                }
                byte[] body = readLimited(exchange.getRequestBody(), MAX_BODY_BYTES);
                if (body == null) {
                    send(exchange, 413, Json.stringify(errorResponse(null, -32600,
                            "INVALID_REQUEST: body exceeds " + MAX_BODY_BYTES + " bytes",
                            map("reason", "body_too_large"))).getBytes(StandardCharsets.UTF_8));
                    return;
                }
                Object response = handleBody(new String(body, StandardCharsets.UTF_8));
                if (response == null) {
                    exchange.sendResponseHeaders(204, -1);
                    return;
                }
                send(exchange, 200, Json.stringify(response).getBytes(StandardCharsets.UTF_8));
            } finally {
                exchange.close();
            }
        }

        /** True when the TCP peer of the exchange is loopback (§12 tokenless allowance). */
        static boolean isLoopbackPeer(HttpExchange exchange) {
            java.net.InetSocketAddress remote = exchange.getRemoteAddress();
            java.net.InetAddress address = remote == null ? null : remote.getAddress();
            return address != null && address.isLoopbackAddress();
        }

        /** True for the bind addresses that need no token (§12 loopback allowance). */
        static boolean isLoopbackHost(String host) {
            String h = host == null ? "" : host.trim().toLowerCase(Locale.ROOT);
            return h.equals("localhost") || h.equals("127.0.0.1") || h.equals("::1") || h.equals("0:0:0:0:0:0:0:1");
        }

        /**
         * Applies {@link CrossSiteGuard} to one exchange. Returns false after answering
         * 403 (no CORS headers); on success reflects an accepted Origin with
         * {@code Vary: Origin} - never {@code *}.
         */
        boolean admitCrossSite(HttpExchange exchange) throws IOException {
            Headers request = exchange.getRequestHeaders();
            String origin = request.getFirst("Origin");
            String secFetchSite = request.getFirst("Sec-Fetch-Site");
            boolean tokenConfigured = opts.token != null && !opts.token.isEmpty();
            String reason = crossSite.refusal(origin, request.getFirst("Host"), tokenConfigured, secFetchSite);
            if (reason != null) {
                String message = "origin_not_allowed".equals(reason)
                        ? "PERMISSION_DENIED: cross-origin request refused (Origin is not loopback or allowlisted)"
                        : "PERMISSION_DENIED: Host is not loopback or allowlisted (DNS rebinding guard)";
                send(exchange, 403, Json.stringify(errorResponse(null, -32007, message, map("reason", reason)))
                        .getBytes(StandardCharsets.UTF_8));
                return false;
            }
            if (origin != null) {
                Headers response = exchange.getResponseHeaders();
                response.set("Access-Control-Allow-Origin", origin.trim());
                response.add("Vary", "Origin");
            }
            return true;
        }

        boolean authorized(HttpExchange exchange) {
            String provided = exchange.getRequestHeaders().getFirst("X-OUMV-Auth-Token");
            if (provided != null) {
                provided = provided.trim();
            }
            if (provided == null || provided.isEmpty()) {
                // Legacy spelling, accepted as an alias until the next MAJOR (§2.2).
                String legacy = exchange.getRequestHeaders().getFirst("X-OUMV-Session-Token");
                provided = legacy == null ? null : legacy.trim();
            }
            if (provided == null || provided.isEmpty()) {
                String authorization = exchange.getRequestHeaders().getFirst("Authorization");
                if (authorization != null && authorization.toLowerCase(Locale.ROOT).startsWith("bearer ")) {
                    provided = authorization.substring(7).trim();
                }
            }
            if (provided == null || provided.isEmpty()) {
                return false;
            }
            return MessageDigest.isEqual(provided.getBytes(StandardCharsets.UTF_8),
                    opts.token.getBytes(StandardCharsets.UTF_8));
        }

        void handleHttpHealth(HttpExchange exchange) throws IOException {
            if (!admitCrossSite(exchange)) {
                return;
            }
            if (!"GET".equalsIgnoreCase(exchange.getRequestMethod())) {
                send(exchange, 405, Json.stringify(errorResponse(null, -32600,
                        "INVALID_REQUEST: health is GET-only", map("reason", "method_not_allowed")))
                        .getBytes(StandardCharsets.UTF_8));
                return;
            }
            Map<String, Object> health = map(
                    "name", NAME,
                    "version", VERSION,
                    "profile", PROFILE,
                    "protocolVersion", PROTOCOL_VERSION,
                    "framework", FRAMEWORK,
                    "observeLevels", Arrays.asList(observeLevels()),
                    "transports", list("http", "stdio"),
                    "routes", index().routes.size(),
                    "uptimeSeconds", Math.max(0, Instant.now().getEpochSecond() - startedAt.getEpochSecond()));
            send(exchange, 200, Json.stringify(health).getBytes(StandardCharsets.UTF_8));
        }

        static void send(HttpExchange exchange, int status, byte[] body) throws IOException {
            Headers headers = exchange.getResponseHeaders();
            headers.set("Content-Type", "application/json; charset=utf-8");
            headers.set("Cache-Control", "no-store");
            exchange.sendResponseHeaders(status, body.length == 0 ? -1 : body.length);
            if (body.length > 0) {
                try (OutputStream out = exchange.getResponseBody()) {
                    out.write(body);
                }
            }
        }

        static byte[] readLimited(InputStream in, int limit) throws IOException {
            ByteArrayOutputStream buffer = new ByteArrayOutputStream();
            byte[] chunk = new byte[8192];
            int total = 0;
            while (true) {
                int read = in.read(chunk);
                if (read < 0) {
                    return buffer.toByteArray();
                }
                total += read;
                if (total > limit) {
                    return null;
                }
                buffer.write(chunk, 0, read);
            }
        }

        // ---- descriptor (spec §9.2)

        String writeDescriptor(String url) throws IOException {
            Path path = descriptorPath(ws.root);
            createPrivateDir(path.getParent());
            try (AutoCloseable lock = acquireLockFile(path.resolveSibling(path.getFileName() + ".lock"), 10_000L, 10_000L)) {
                Map<String, Object> registry = readRegistry(path);
                Map<String, Object> descriptor = map(
                        "type", PROFILE,
                        "name", NAME,
                        "version", VERSION,
                        "url", url,
                        "pid", ProcessHandle.current().pid(),
                        "workspace", ws.root.toString(),
                        "capabilities", map(
                                "observeLevels", Arrays.asList(observeLevels()),
                                "transports", list("http"),
                                "causality", false,
                                "occ", !opts.readOnly,
                                "verify", !opts.readOnly,
                                "readOnly", opts.readOnly),
                        "startedAt", DateTimeFormatter.ISO_INSTANT.format(Instant.now()));
                if (opts.token != null) {
                    descriptor.put("authToken", opts.token);
                    // Legacy alias for one MINOR (§9.2, wire 1.11.0).
                    descriptor.put("sessionToken", opts.token);
                }
                registry.put("backend", descriptor);
                registry.put("workspaceRoot", ws.root.toString());
                registry.put("pid", ProcessHandle.current().pid());
                registry.put("updatedAt", System.currentTimeMillis());
                writeRegistry(path, registry);
            } catch (IOException err) {
                throw err;
            } catch (Exception err) {
                throw new IOException("descriptor lock failed: " + err.getMessage(), err);
            }
            return path.toString();
        }

        void deleteDescriptor() {
            if (descriptorFile == null) {
                return;
            }
            Path path = Paths.get(descriptorFile);
            try (AutoCloseable lock = acquireLockFile(path.resolveSibling(path.getFileName() + ".lock"), 10_000L, 10_000L)) {
                Map<String, Object> registry = readRegistry(path);
                Object backendObj = registry.get("backend");
                long myPid = ProcessHandle.current().pid();
                if (backendObj instanceof Map) {
                    Object pidObj = ((Map<?, ?>) backendObj).get("pid");
                    if (pidObj instanceof Number) {
                        long ownerPid = ((Number) pidObj).longValue();
                        if (ownerPid > 0 && ownerPid != myPid && isPidAlive(ownerPid)) {
                            return;
                        }
                    }
                }
                registry.remove("backend");
                if (!registry.containsKey("frontend")) {
                    Files.deleteIfExists(path);
                } else {
                    writeRegistry(path, registry);
                }
            } catch (Exception err) {
                System.err.println("[" + NAME + "] descriptor cleanup failed: " + err.getMessage());
            }
        }


        static Path descriptorPath(Path root) throws IOException {
            String home = System.getenv("TOKENSAFE_HOME");
            Path base = (home != null && !home.isBlank())
                    ? Paths.get(home)
                    : Paths.get(System.getProperty("user.home"), ".tokensafe");
            Path real = root.toRealPath();
            String digest = sha256(real.toString().getBytes(StandardCharsets.UTF_8)).substring("sha256:".length());
            return base.resolve("runtimes").resolve(digest.substring(0, 16) + ".json");
        }

        static Map<String, Object> readRegistry(Path path) {
            Map<String, Object> registry = new LinkedHashMap<>();
            if (!Files.isRegularFile(path)) {
                return registry;
            }
            try {
                String raw = new String(Files.readAllBytes(path), StandardCharsets.UTF_8);
                Object parsed = Json.parse(raw);
                if (parsed instanceof Map) {
                    for (Map.Entry<String, Object> entry : castMap(parsed).entrySet()) {
                        registry.put(entry.getKey(), entry.getValue());
                    }
                }
            } catch (IOException | Json.ParseException ignored) {
                // a corrupt registry must not block startup
            }
            return registry;
        }

        static void writeRegistry(Path path, Map<String, Object> registry) throws IOException {
            createPrivateDir(path.getParent());
            Path temp = path.resolveSibling("." + path.getFileName() + "." + ProcessHandle.current().pid() + "." + randomHex(6) + ".tmp");
            byte[] bytes = (Json.stringify(registry) + "\n").getBytes(StandardCharsets.UTF_8);
            try {
                writePrivateFile(temp, bytes);
                try {
                    Files.move(temp, path, StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING);
                } catch (IOException err) {
                    Files.move(temp, path, StandardCopyOption.REPLACE_EXISTING);
                }
            } catch (IOException err) {
                try {
                    Files.deleteIfExists(temp);
                } catch (IOException ignored) {
                }
                throw err;
            }
        }
    }

    // ---- canonical private files & cross-language O_EXCL lockfile (matching file-lock.ts)

    static void createPrivateDir(Path dir) throws IOException {
        if (dir == null) {
            return;
        }
        Files.createDirectories(dir);
        try {
            Files.setPosixFilePermissions(dir, PosixFilePermissions.fromString("rwx------"));
        } catch (UnsupportedOperationException ignored) {
            // non-POSIX filesystem
        }
    }

    static void writePrivateFile(Path file, byte[] bytes) throws IOException {
        createPrivateDir(file.getParent());
        try {
            java.nio.file.attribute.FileAttribute<Set<java.nio.file.attribute.PosixFilePermission>> attrs =
                    PosixFilePermissions.asFileAttribute(PosixFilePermissions.fromString("rw-------"));
            Files.createFile(file, attrs);
            Files.write(file, bytes, java.nio.file.StandardOpenOption.WRITE,
                    java.nio.file.StandardOpenOption.TRUNCATE_EXISTING);
        } catch (UnsupportedOperationException nonPosix) {
            Files.write(file, bytes, java.nio.file.StandardOpenOption.CREATE_NEW,
                    java.nio.file.StandardOpenOption.WRITE);
        }
    }

    static Path canonicalLockPathForFile(Path target) {
        String home = System.getenv("TOKENSAFE_HOME");
        Path base = (home != null && !home.isBlank())
                ? Paths.get(home).toAbsolutePath().normalize()
                : Paths.get(System.getProperty("user.home"), ".tokensafe").toAbsolutePath().normalize();
        Path abs = target.toAbsolutePath().normalize();
        String canonical = abs.toString();
        try {
            canonical = Workspace.realish(abs).toString();
        } catch (RpcException ignored) {
            try {
                canonical = abs.toRealPath().toString();
            } catch (IOException ignored2) {
            }
        }
        String digest = sha256(canonical.getBytes(StandardCharsets.UTF_8)).substring("sha256:".length());
        return base.resolve("locks").resolve(digest.substring(0, 16) + ".lock");
    }

    static boolean isPidAlive(long pid) {
        if (pid <= 0) {
            return false;
        }
        return ProcessHandle.of(pid).map(ProcessHandle::isAlive).orElse(false);
    }

    static Map<String, Object> readLockMeta(Path lockPath) {
        try {
            String raw = Files.readString(lockPath, StandardCharsets.UTF_8).trim();
            if (raw.isEmpty()) {
                return null;
            }
            Object parsed = Json.parse(raw);
            if (!(parsed instanceof Map)) {
                return null;
            }
            Map<String, Object> out = new LinkedHashMap<>();
            for (Map.Entry<?, ?> entry : ((Map<?, ?>) parsed).entrySet()) {
                if (entry.getKey() instanceof String) {
                    out.put((String) entry.getKey(), entry.getValue());
                }
            }
            return out;
        } catch (IOException | Json.ParseException ignored) {
            return null;
        }
    }

    static boolean isLockStale(Path lockPath, long staleMs) {
        long mtimeMs;
        try {
            mtimeMs = Files.getLastModifiedTime(lockPath).toMillis();
        } catch (IOException err) {
            return false;
        }
        Map<String, Object> meta = readLockMeta(lockPath);
        if (meta != null) {
            Object pidObj = meta.get("pid");
            if (pidObj instanceof Number) {
                long pid = ((Number) pidObj).longValue();
                if (pid > 0 && !isPidAlive(pid)) {
                    return true;
                }
            }
            Object startedObj = meta.get("startedAt");
            if (startedObj instanceof Number) {
                long startedAt = ((Number) startedObj).longValue();
                if (startedAt > 0 && System.currentTimeMillis() - startedAt > staleMs) {
                    return true;
                }
            }
            return false;
        }
        long graceMs = Math.max(staleMs, 2_000L);
        return System.currentTimeMillis() - mtimeMs > graceMs;
    }

    static boolean tryReclaimLock(Path lockPath, long staleMs) {
        if (!isLockStale(lockPath, staleMs)) {
            return false;
        }
        Path reclaimPath = lockPath.resolveSibling(lockPath.getFileName() + ".reclaim");
        boolean guardHeld = false;
        try {
            try {
                writePrivateFile(reclaimPath, new byte[0]);
                guardHeld = true;
            } catch (java.nio.file.FileAlreadyExistsException exists) {
                if (System.currentTimeMillis() - Files.getLastModifiedTime(reclaimPath).toMillis() > 5_000L) {
                    Files.deleteIfExists(reclaimPath);
                    writePrivateFile(reclaimPath, new byte[0]);
                    guardHeld = true;
                }
            }
            if (!guardHeld) {
                return false;
            }
            if (!Files.exists(lockPath)) {
                return true;
            }
            if (!isLockStale(lockPath, staleMs)) {
                return false;
            }
            return Files.deleteIfExists(lockPath);
        } catch (IOException ignored) {
            return false;
        } finally {
            if (guardHeld) {
                try {
                    Files.deleteIfExists(reclaimPath);
                } catch (IOException ignored) {
                }
            }
        }
    }

    static AutoCloseable acquireLockFile(Path lockPath, long timeoutMs, long staleMs) throws IOException {
        createPrivateDir(lockPath.getParent());
        String token = randomHex(16);
        byte[] metaBytes = Json.stringify(map(
                "pid", ProcessHandle.current().pid(),
                "startedAt", System.currentTimeMillis(),
                "token", token)).getBytes(StandardCharsets.UTF_8);
        long deadline = System.currentTimeMillis() + timeoutMs;
        while (true) {
            try {
                writePrivateFile(lockPath, metaBytes);
                return () -> {
                    Map<String, Object> info = readLockMeta(lockPath);
                    if (info == null || token.equals(info.get("token")) || info.get("token") == null) {
                        try {
                            Files.deleteIfExists(lockPath);
                        } catch (IOException ignored) {
                        }
                    }
                };
            } catch (java.nio.file.FileAlreadyExistsException exists) {
                if (tryReclaimLock(lockPath, staleMs)) {
                    continue;
                }
                if (System.currentTimeMillis() >= deadline) {
                    throw new IOException("timed out acquiring lock " + lockPath);
                }
                try {
                    Thread.sleep(10L);
                } catch (InterruptedException ie) {
                    Thread.currentThread().interrupt();
                    throw new IOException("interrupted acquiring lock " + lockPath, ie);
                }
            }
        }
    }

    static List<AutoCloseable> acquireCanonicalLocks(List<Path> targets) throws RpcException {
        Set<Path> unique = new TreeSet<>(Comparator.comparing(Path::toString));
        for (Path target : targets) {
            unique.add(canonicalLockPathForFile(target));
        }
        List<AutoCloseable> held = new ArrayList<>();
        try {
            for (Path lockPath : unique) {
                held.add(acquireLockFile(lockPath, 5_000L, 60_000L));
            }
            return held;
        } catch (IOException err) {
            releaseLocks(held);
            throw new RpcException(-32603, "failed to acquire file lock: " + err.getMessage(), null);
        }
    }

    static void releaseLocks(List<AutoCloseable> locks) {
        for (int i = locks.size() - 1; i >= 0; i--) {
            try {
                locks.get(i).close();
            } catch (Exception ignored) {
            }
        }
    }
}


package dev.tokensafe.oumv;

import java.net.URI;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.Locale;
import java.util.Set;

/**
 * Pure-JDK ThreadLocal outbound HTTP/broker side-effect guard for OUMV sandboxed verify.
 *
 * <p>Blocks or stubs outbound calls during dry-run verification while propagating
 * {@code X-OUMV-Sandbox-Session} and {@code traceparent} to allowlisted/loopback services.
 */
public final class OumvOutboundGuard {

    public static final class SideEffectBlockedException extends RuntimeException {
        public SideEffectBlockedException(String message) {
            super(message);
        }
    }

    public static final class SideEffectRecord {
        public final String kind;
        public final String target;
        public final String method;
        public final String topic;
        public final String action;
        public final String summary;

        public SideEffectRecord(String kind, String target, String method, String topic, String action, String summary) {
            this.kind = kind;
            this.target = target;
            this.method = method;
            this.topic = topic;
            this.action = action;
            this.summary = summary;
        }
    }

    private static final class State {
        final String mode;
        final Set<String> allowHosts;
        final String sandboxSession;
        final String traceparent;
        final List<SideEffectRecord> captured = new ArrayList<>();
        boolean blocked;

        State(String mode, Set<String> allowHosts, String sandboxSession, String traceparent) {
            this.mode = mode;
            this.allowHosts = allowHosts == null ? Collections.emptySet() : allowHosts;
            this.sandboxSession = sandboxSession == null ? "" : sandboxSession.trim();
            this.traceparent = traceparent == null ? "" : traceparent.trim();
        }
    }

    private static final ThreadLocal<State> ACTIVE = new ThreadLocal<>();

    private OumvOutboundGuard() {}

    public static void enter(String mode, Set<String> allowHosts, String sandboxSession, String traceparent) {
        String norm = mode == null ? "fail_closed" : mode.trim().toLowerCase(Locale.ROOT);
        if (!"fail_closed".equals(norm) && !"record_stub".equals(norm) && !"allow".equals(norm)) {
            norm = "fail_closed";
        }
        ACTIVE.set(new State(norm, allowHosts, sandboxSession, traceparent));
    }

    public static List<SideEffectRecord> exitAndCollect() {
        State s = ACTIVE.get();
        ACTIVE.remove();
        return s == null ? Collections.emptyList() : s.captured;
    }

    public static boolean isActive() {
        return ACTIVE.get() != null;
    }

    public static String activeSandboxSession() {
        State s = ACTIVE.get();
        return s == null ? "" : s.sandboxSession;
    }

    public static String activeTraceparent() {
        State s = ACTIVE.get();
        return s == null ? "" : s.traceparent;
    }

    private static boolean isAllowedHost(State s, String url) {
        try {
            URI u = URI.create(url);
            String host = u.getHost() == null ? "" : u.getHost().toLowerCase(Locale.ROOT);
            if ("127.0.0.1".equals(host) || "localhost".equals(host) || "::1".equals(host)) {
                return true;
            }
            int port = u.getPort();
            String hostPort = port > 0 ? host + ":" + port : host;
            for (String allowed : s.allowHosts) {
                String al = allowed == null ? "" : allowed.trim().toLowerCase(Locale.ROOT);
                if (!al.isEmpty() && (host.equals(al) || hostPort.equals(al))) {
                    return true;
                }
            }
        } catch (IllegalArgumentException ignored) {
            return false;
        }
        return false;
    }

    private static String safeTarget(String url) {
        try {
            URI u = URI.create(url);
            String h = u.getHost() == null ? "" : u.getHost();
            String p = u.getRawPath() == null ? "" : u.getRawPath();
            return (h + p).isEmpty() ? url : h + p;
        } catch (IllegalArgumentException ignored) {
            return url;
        }
    }

    /** Returns true when caller should proceed with HTTP request, false when stubbed. */
    public static boolean checkHttp(String method, String url) {
        State s = ACTIVE.get();
        if (s == null) {
            return true;
        }
        String m = method == null ? "GET" : method.toUpperCase(Locale.ROOT);
        String target = safeTarget(url);
        if (isAllowedHost(s, url) || "allow".equals(s.mode)) {
            s.captured.add(new SideEffectRecord("http", target, m, null, "allowed", null));
            return true;
        }
        if ("record_stub".equals(s.mode)) {
            s.captured.add(new SideEffectRecord("http", target, m, null, "stubbed", "outbound HTTP stubbed by sandbox"));
            return false;
        }
        s.blocked = true;
        s.captured.add(new SideEffectRecord("http", target, m, null, "blocked", "outbound HTTP blocked by fail_closed sandbox"));
        throw new SideEffectBlockedException("OUMV_SIDE_EFFECT_BLOCKED: " + m + " " + target);
    }

    public static void checkBroker(String broker, String topic) {
        State s = ACTIVE.get();
        if (s == null) {
            return;
        }
        String target = broker + "://" + topic;
        if ("allow".equals(s.mode)) {
            s.captured.add(new SideEffectRecord("broker", target, null, topic, "allowed", null));
            return;
        }
        if ("record_stub".equals(s.mode)) {
            s.captured.add(new SideEffectRecord("broker", target, null, topic, "stubbed", "broker publish suppressed by sandbox"));
            return;
        }
        s.blocked = true;
        s.captured.add(new SideEffectRecord("broker", target, null, topic, "blocked", "broker publish blocked by fail_closed sandbox"));
        throw new SideEffectBlockedException("OUMV_SIDE_EFFECT_BLOCKED: broker " + target);
    }

    public static String toCompactHeader(List<SideEffectRecord> records) {
        if (records == null || records.isEmpty()) {
            return "";
        }
        StringBuilder sb = new StringBuilder();
        for (int i = 0; i < records.size(); i++) {
            SideEffectRecord r = records.get(i);
            if (i > 0) {
                sb.append(';');
            }
            sb.append(r.kind).append('|').append(r.action).append('|').append(r.target.replace(';', '_').replace('|', '_'));
        }
        return sb.toString();
    }
}

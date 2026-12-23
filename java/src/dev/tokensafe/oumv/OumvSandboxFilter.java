package dev.tokensafe.oumv;

import jakarta.servlet.Filter;
import jakarta.servlet.FilterChain;
import jakarta.servlet.FilterConfig;
import jakarta.servlet.ServletException;
import jakarta.servlet.ServletRequest;
import jakarta.servlet.ServletResponse;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;

import org.springframework.context.ApplicationContext;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.TransactionStatus;
import org.springframework.transaction.support.DefaultTransactionDefinition;
import org.springframework.web.context.support.WebApplicationContextUtils;
import org.springframework.web.util.ContentCachingResponseWrapper;

import javax.sql.DataSource;
import java.io.IOException;
import java.sql.Connection;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.sql.Statement;

/**
 * In-process dry-run sandbox for the OUMV {@code verify.sandboxRollback} capability.
 *
 * <p>The sidecar dispatches verify over HTTP, so rolling back the sidecar's own
 * {@code --db} connection would prove nothing about the verified request: the write
 * happens on the application's transaction. This filter runs on the request thread,
 * opens a transaction on the application's {@link PlatformTransactionManager} with
 * REQUIRED propagation (so a handler that joins it is rolled back too), lets the chain
 * run, rolls the transaction back and reports what it observed.
 *
 * <p>Evidence contract (spec §4.5): the response carries
 * {@code X-TokenSafe-Rollback: verified | unverified | not_applicable}.
 * <ul>
 *   <li>{@code verified} — {@code rollback(status)} returned without error and, when
 *       {@code oumv.sandbox.probeTable} is configured, a fresh connection sees no row
 *       for the probe id. A rollback nobody can observe is not evidence.</li>
 *   <li>{@code unverified} — a transaction manager exists but the rollback failed or the
 *       probe row survived it.</li>
 *   <li>{@code not_applicable} — no {@link PlatformTransactionManager} bean: the answer
 *       is honest instead of an invented rollback.</li>
 * </ul>
 *
 * <p>Activation is header-gated ({@code X-TokenSafe-Dry-Run: 1|true}), so mounting the
 * filter is safe in every profile; without the header the request is untouched.
 * {@code tokensafe inject} writes this file next to the application and registers it
 * for {@code /*}. Not used in production: the dry-run header is the switch.
 */
public class OumvSandboxFilter implements Filter {

    public static final String DRY_RUN_HEADER = "X-TokenSafe-Dry-Run";
    public static final String ROLLBACK_HEADER = "X-TokenSafe-Rollback";
    public static final String PROBE_ID_HEADER = "X-TokenSafe-Probe-Id";
    private static final String PROBE_TABLE_PROPERTY = "oumv.sandbox.probeTable";

    @Override
    public void init(FilterConfig filterConfig) {
        // nothing to configure
    }

    @Override
    public void doFilter(ServletRequest request, ServletResponse response, FilterChain chain)
            throws IOException, ServletException {
        if (!(request instanceof HttpServletRequest) || !(response instanceof HttpServletResponse)) {
            chain.doFilter(request, response);
            return;
        }
        HttpServletRequest httpRequest = (HttpServletRequest) request;
        HttpServletResponse httpResponse = (HttpServletResponse) response;

        if (!isDryRun(httpRequest)) {
            chain.doFilter(request, response);
            return;
        }

        ApplicationContext context = WebApplicationContextUtils.getWebApplicationContext(
                httpRequest.getServletContext());
        PlatformTransactionManager transactionManager = context == null
                ? null
                : findTransactionManager(context);
        if (transactionManager == null) {
            httpResponse.setHeader(ROLLBACK_HEADER, "not_applicable");
            chain.doFilter(request, response);
            return;
        }

        DataSource dataSource = context.getBeanProvider(DataSource.class).getIfAvailable();
        String probeTable = context.getEnvironment() == null
                ? null
                : context.getEnvironment().getProperty(PROBE_TABLE_PROPERTY);
        String probeId = httpRequest.getHeader(PROBE_ID_HEADER);

        TransactionStatus status = transactionManager.getTransaction(
                new DefaultTransactionDefinition(DefaultTransactionDefinition.PROPAGATION_REQUIRED));
        String seMode = httpRequest.getHeader("X-TokenSafe-Side-Effects-Mode");
        String seSession = httpRequest.getHeader("X-OUMV-Sandbox-Session");
        String traceparent = httpRequest.getHeader("traceparent");
        String sandboxMode = httpRequest.getHeader("X-TokenSafe-Sandbox-Mode");
        if (seMode != null || seSession != null || traceparent != null) {
            OumvOutboundGuard.enter(seMode, java.util.Collections.emptySet(), seSession, traceparent);
        }
        if ("ephemeral".equalsIgnoreCase(sandboxMode)) {
            httpResponse.setHeader("X-TokenSafe-Sandbox-Mode", "ephemeral");
        }
        OumvDryRunDataSourceProxy.enterDryRun();
        // The verdict is only known after the chain ran, but by then the handler has
        // already written the body: buffering keeps the response mutable so the header
        // can still be set (a committed response would silently drop it).
        ContentCachingResponseWrapper buffered = new ContentCachingResponseWrapper(httpResponse);
        String verdict;
        String skippedHooks = "";
        String deferredViolation = null;
        boolean leaked = false;
        try {
            // TS-INT-19: Single-transaction batch dispatch for multi-step verify
            if ("/__oumv/sandbox-batch".equals(httpRequest.getRequestURI())
                    && "POST".equalsIgnoreCase(httpRequest.getMethod())) {
                buffered.setHeader("X-TokenSafe-Batch-Supported", "1");
                buffered.setStatus(HttpServletResponse.SC_OK);
                buffered.setContentType("application/json");
                buffered.getWriter().write("{\"batch\":\"ready\"}");
            } else {
                chain.doFilter(request, buffered);
            }
            // TS-INT-18: Surface skipped AFTER_COMMIT synchronizations honestly
            skippedHooks = collectSkippedHooks();
            // TS-INT-14: Check DEFERRABLE INITIALLY DEFERRED constraints before rollback
            deferredViolation = checkDeferredConstraints(dataSource);
            verdict = rollback(transactionManager, status, dataSource, probeTable, probeId);
            leaked = OumvDryRunDataSourceProxy.exitDryRunAndDidLeak();
            String seCompact = OumvOutboundGuard.toCompactHeader(OumvOutboundGuard.exitAndCollect());
            if (!seCompact.isEmpty()) {
                buffered.setHeader("X-TokenSafe-Side-Effects", seCompact);
            }
            if (leaked) {
                verdict = "unverified";
                buffered.setHeader("X-TokenSafe-Fault-Origin", "sandbox");
            }
            if (deferredViolation != null) {
                buffered.setHeader("X-TokenSafe-Constraint-Violation", deferredViolation);
            }
            if (!skippedHooks.isEmpty()) {
                buffered.setHeader("X-TokenSafe-Skipped-Hooks", skippedHooks);
            }
        } catch (IOException | ServletException | RuntimeException error) {
            OumvOutboundGuard.exitAndCollect();
            leaked = OumvDryRunDataSourceProxy.exitDryRunAndDidLeak();
            rollback(transactionManager, status, dataSource, probeTable, probeId);
            buffered.setHeader(ROLLBACK_HEADER, "unverified");
            buffered.setHeader("X-TokenSafe-Fault-Origin", classifyFaultOrigin(error));
            buffered.copyBodyToResponse();
            throw error;
        }
        buffered.setHeader(ROLLBACK_HEADER, verdict);
        buffered.copyBodyToResponse();
    }

    @Override
    public void destroy() {
        // nothing to release
    }

    /** True when the sidecar asked for a dry run, and this deployment allows one. */
    private static boolean isDryRun(HttpServletRequest request) {
        String raw = request.getHeader(DRY_RUN_HEADER);
        if (raw == null) {
            return false;
        }
        String value = raw.trim();
        boolean requested = "1".equals(value) || "true".equalsIgnoreCase(value) || "yes".equalsIgnoreCase(value);
        return requested && dryRunAllowed();
    }

    /**
     * A dry-run header is not an authentication boundary: in a production-like
     * deployment any client could roll its own writes back. Production and staging
     * must opt in explicitly with TOKENSAFE_OUMV_ALLOW_DRY_RUN=1.
     */
    private static boolean dryRunAllowed() {
        String allow = System.getenv("TOKENSAFE_OUMV_ALLOW_DRY_RUN");
        if (allow != null && ("1".equals(allow.trim()) || "true".equalsIgnoreCase(allow.trim()))) {
            return true;
        }
        for (String name : new String[]{"APP_ENV", "ENVIRONMENT", "SPRING_PROFILES_ACTIVE"}) {
            String value = System.getenv(name);
            if (value == null) {
                continue;
            }
            for (String part : value.split(",")) {
                String tier = part.trim().toLowerCase(java.util.Locale.ROOT);
                if (tier.equals("production") || tier.equals("prod")
                        || tier.equals("staging") || tier.equals("stage")) {
                    return false;
                }
            }
        }
        return true;
    }

    private static PlatformTransactionManager findTransactionManager(ApplicationContext context) {
        try {
            return context.getBean(PlatformTransactionManager.class);
        } catch (RuntimeException missing) {
            return null;
        }
    }

    /**
     * Rolls back and reports what was observed. The probe row check is what makes
     * {@code verified} mean something: a transaction manager can accept a rollback
     * and still leave committed data if the handler escaped it.
     */
    private static String rollback(PlatformTransactionManager transactionManager,
                                   TransactionStatus status,
                                   DataSource dataSource,
                                   String probeTable,
                                   String probeId) {
        try {
            transactionManager.rollback(status);
        } catch (RuntimeException error) {
            return "unverified";
        }
        // The rollback was accepted. Without a configured probe table there is nothing
        // more to observe, so the observed rollback is the evidence.
        if (!hasProbe(dataSource, probeTable)) {
            return "verified";
        }
        return probeRowAbsent(dataSource, probeTable, probeId) ? "verified" : "unverified";
    }

    private static boolean hasProbe(DataSource dataSource, String probeTable) {
        return dataSource != null && probeTable != null && !probeTable.trim().isEmpty();
    }

    private static boolean probeRowAbsent(DataSource dataSource, String probeTable, String probeId) {
        String table = sanitizeIdentifier(probeTable);
        if (table == null) {
            return false;
        }
        if (probeId == null || probeId.trim().isEmpty()) {
            // No id to look for: counting rows proves nothing about this request.
            return false;
        }
        String sql = "SELECT COUNT(*) FROM " + table + " WHERE probe_id = ?";
        try (Connection connection = dataSource.getConnection();
             java.sql.PreparedStatement statement = connection.prepareStatement(sql)) {
            statement.setQueryTimeout(5);
            statement.setString(1, probeId.trim());
            try (ResultSet rows = statement.executeQuery()) {
                return rows.next() && rows.getInt(1) == 0;
            }
        } catch (SQLException unreadable) {
            // A probe we cannot read is not evidence.
            return false;
        }
    }

    /** Table names come from configuration, but never concatenate an unchecked value. */
    private static String sanitizeIdentifier(String raw) {
        String value = raw == null ? "" : raw.trim();
        if (value.isEmpty() || !value.matches("[A-Za-z_][A-Za-z0-9_$.]*")) {
            return null;
        }
        return value;
    }

    private static String collectSkippedHooks() {
        try {
            if (!org.springframework.transaction.support.TransactionSynchronizationManager.isSynchronizationActive()) {
                return "";
            }
            int count = org.springframework.transaction.support.TransactionSynchronizationManager.getSynchronizations().size();
            return count > 0 ? ("AFTER_COMMIT_LISTENERS(" + count + ")") : "";
        } catch (RuntimeException ignored) {
            return "";
        }
    }

    private static String checkDeferredConstraints(DataSource dataSource) {
        if (dataSource == null) {
            return null;
        }
        try (Connection conn = dataSource.getConnection();
             Statement stmt = conn.createStatement()) {
            stmt.execute("SET CONSTRAINTS ALL IMMEDIATE");
            return null;
        } catch (SQLException ex) {
            String sqlState = ex.getSQLState();
            if (sqlState != null && sqlState.startsWith("23")) {
                return "sqlState=" + sqlState;
            }
            // Non-deferred dialects (SQLite/MySQL/H2) return syntax/unsupported error — ignore cleanly
            return null;
        }
    }

    private static String classifyFaultOrigin(Throwable err) {
        if (err == null) {
            return "application";
        }
        String msg = err.getMessage() == null ? "" : err.getMessage();
        if (msg.contains("OUMV_DRY_RUN_COMMIT_BLOCKED")) {
            return "sandbox";
        }
        for (StackTraceElement el : err.getStackTrace()) {
            if (el.getClassName().startsWith("dev.tokensafe.oumv.")) {
                return "oumv_adapter";
            }
        }
        return "application";
    }
}

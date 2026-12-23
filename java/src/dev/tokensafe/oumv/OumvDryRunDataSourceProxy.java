package dev.tokensafe.oumv;

import javax.sql.DataSource;
import java.io.PrintWriter;
import java.lang.reflect.InvocationHandler;
import java.lang.reflect.Method;
import java.lang.reflect.Proxy;
import java.sql.Connection;
import java.sql.SQLException;
import java.sql.SQLFeatureNotSupportedException;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.logging.Logger;

/**
 * Dev-only DataSource proxy for OUMV dry-run sandboxes (TS-INT-18).
 *
 * <p>Tracks whether a request thread is inside {@code X-TokenSafe-Dry-Run}. If any
 * nested/escaped connection (such as {@code @Transactional(propagation = REQUIRES_NEW)}
 * or an {@code @Async} worker spawned during the dry-run window) attempts to call
 * {@code Connection.commit()}, this proxy records the leak and blocks the commit so
 * {@link OumvSandboxFilter} can return {@code X-TokenSafe-Rollback: unverified} and
 * {@code X-TokenSafe-Fault-Origin: sandbox} even without a manual {@code probeTable}.
 */
public class OumvDryRunDataSourceProxy implements DataSource {

    private static final ThreadLocal<Boolean> DRY_RUN_ACTIVE = ThreadLocal.withInitial(() -> Boolean.FALSE);
    private static final ThreadLocal<AtomicBoolean> COMMIT_ATTEMPTED = new ThreadLocal<>();

    private final DataSource delegate;

    public OumvDryRunDataSourceProxy(DataSource delegate) {
        this.delegate = delegate;
    }

    public static void enterDryRun() {
        DRY_RUN_ACTIVE.set(Boolean.TRUE);
        COMMIT_ATTEMPTED.set(new AtomicBoolean(false));
    }

    public static boolean exitDryRunAndDidLeak() {
        AtomicBoolean flag = COMMIT_ATTEMPTED.get();
        DRY_RUN_ACTIVE.remove();
        COMMIT_ATTEMPTED.remove();
        return flag != null && flag.get();
    }

    public static boolean isDryRunActive() {
        return Boolean.TRUE.equals(DRY_RUN_ACTIVE.get());
    }

    private Connection wrapConnection(final Connection raw) {
        return (Connection) Proxy.newProxyInstance(
                Connection.class.getClassLoader(),
                new Class<?>[]{Connection.class},
                new InvocationHandler() {
                    @Override
                    public Object invoke(Object proxy, Method method, Object[] args) throws Throwable {
                        if ("commit".equals(method.getName()) && isDryRunActive()) {
                            AtomicBoolean flag = COMMIT_ATTEMPTED.get();
                            if (flag != null) {
                                flag.set(true);
                            }
                            throw new SQLException("OUMV_DRY_RUN_COMMIT_BLOCKED: commit attempted during dry-run sandbox (e.g. REQUIRES_NEW)");
                        }
                        return method.invoke(raw, args);
                    }
                });
    }

    @Override
    public Connection getConnection() throws SQLException {
        return wrapConnection(delegate.getConnection());
    }

    @Override
    public Connection getConnection(String username, String password) throws SQLException {
        return wrapConnection(delegate.getConnection(username, password));
    }

    @Override
    public PrintWriter getLogWriter() throws SQLException { return delegate.getLogWriter(); }

    @Override
    public void setLogWriter(PrintWriter out) throws SQLException { delegate.setLogWriter(out); }

    @Override
    public void setLoginTimeout(int seconds) throws SQLException { delegate.setLoginTimeout(seconds); }

    @Override
    public int getLoginTimeout() throws SQLException { return delegate.getLoginTimeout(); }

    @Override
    public Logger getParentLogger() throws SQLFeatureNotSupportedException { return delegate.getParentLogger(); }

    @Override
    public <T> T unwrap(Class<T> iface) throws SQLException {
        if (iface.isInstance(this)) {
            return iface.cast(this);
        }
        return delegate.unwrap(iface);
    }

    @Override
    public boolean isWrapperFor(Class<?> iface) throws SQLException {
        return iface.isInstance(this) || delegate.isWrapperFor(iface);
    }
}

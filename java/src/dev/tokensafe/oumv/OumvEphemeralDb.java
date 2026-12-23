package dev.tokensafe.oumv;

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.nio.file.StandardCopyOption;
import java.sql.Connection;
import java.sql.DriverManager;
import java.sql.SQLException;
import java.sql.Statement;
import java.util.Locale;
import java.util.UUID;

/**
 * Pure-JDK ephemeral database/schema helper for {@code sandbox: {mode: "ephemeral"}}.
 *
 * <p>Supports SQLite file clones, isolated in-memory H2 instances, and validated
 * PostgreSQL temporary schemas ({@code oumv_eph_<hex>}) dropped on close.
 */
public final class OumvEphemeralDb {

    public static final class EphemeralHandle implements AutoCloseable {
        public final String driver;
        public final String jdbcUrl;
        public final String schemaName;
        private final Path tempFile;
        private final String adminUrl;

        EphemeralHandle(String driver, String jdbcUrl, String schemaName, Path tempFile, String adminUrl) {
            this.driver = driver;
            this.jdbcUrl = jdbcUrl;
            this.schemaName = schemaName;
            this.tempFile = tempFile;
            this.adminUrl = adminUrl;
        }

        @Override
        public void close() {
            if (tempFile != null) {
                try {
                    Files.deleteIfExists(tempFile);
                } catch (IOException ignored) {
                    // best effort cleanup
                }
            }
            if (schemaName != null && adminUrl != null && schemaName.matches("oumv_eph_[a-f0-9]+")) {
                try (Connection c = DriverManager.getConnection(adminUrl);
                     Statement s = c.createStatement()) {
                    s.execute("DROP SCHEMA IF EXISTS " + schemaName + " CASCADE");
                } catch (SQLException ignored) {
                    // best effort cleanup
                }
            }
        }
    }

    private OumvEphemeralDb() {}

    public static EphemeralHandle create(String baseJdbcUrl) throws IOException, SQLException {
        if (baseJdbcUrl == null || baseJdbcUrl.isBlank()) {
            throw new IllegalArgumentException("baseJdbcUrl is required");
        }
        String suffix = UUID.randomUUID().toString().replace("-", "").substring(0, 12);
        String low = baseJdbcUrl.toLowerCase(Locale.ROOT);
        if (low.startsWith("jdbc:sqlite:")) {
            String rawPath = baseJdbcUrl.substring("jdbc:sqlite:".length());
            if (":memory:".equals(rawPath)) {
                return new EphemeralHandle("sqlite", "jdbc:sqlite::memory:", null, null, null);
            }
            Path src = Paths.get(rawPath);
            Path clone = Files.createTempFile("oumv-eph-" + suffix + "-", ".db");
            if (Files.exists(src)) {
                Files.copy(src, clone, StandardCopyOption.REPLACE_EXISTING);
            }
            return new EphemeralHandle("sqlite", "jdbc:sqlite:" + clone.toAbsolutePath(), null, clone, null);
        }
        if (low.startsWith("jdbc:h2:")) {
            String url = "jdbc:h2:mem:oumv_eph_" + suffix + ";DB_CLOSE_DELAY=-1";
            return new EphemeralHandle("h2", url, "oumv_eph_" + suffix, null, null);
        }
        if (low.startsWith("jdbc:postgresql://")) {
            String schema = "oumv_eph_" + suffix;
            try (Connection c = DriverManager.getConnection(baseJdbcUrl);
                 Statement s = c.createStatement()) {
                s.execute("CREATE SCHEMA " + schema);
            }
            String sep = baseJdbcUrl.contains("?") ? "&" : "?";
            return new EphemeralHandle("postgresql", baseJdbcUrl + sep + "currentSchema=" + schema, schema, null, baseJdbcUrl);
        }
        throw new UnsupportedOperationException("Unsupported JDBC URL for ephemeral sandbox: " + baseJdbcUrl);
    }
}

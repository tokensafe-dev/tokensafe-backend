package com.example.demo.sandbox;

import dev.tokensafe.oumv.OumvSandboxFilter;
import org.springframework.boot.CommandLineRunner;
import org.springframework.boot.web.servlet.FilterRegistrationBean;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.datasource.DataSourceTransactionManager;
import org.springframework.jdbc.datasource.DriverManagerDataSource;
import org.springframework.transaction.PlatformTransactionManager;

import javax.sql.DataSource;

/**
 * §4.5 certification wiring: the OUMV dry-run filter needs the application's own
 * transaction manager and a probe table it can read back after the rollback.
 *
 * The table is created before any request runs, i.e. outside the dry-run
 * transaction — otherwise the rollback would remove the table the middleware is
 * about to look for.
 */
@Configuration
public class SandboxConfig {

    @Bean
    public DataSource dataSource() {
        DriverManagerDataSource source = new DriverManagerDataSource();
        source.setDriverClassName("org.sqlite.JDBC");
        source.setUrl(System.getProperty("oumv.cert.db", "jdbc:sqlite:/tmp/oumv-cert-spring.db"));
        return source;
    }

    @Bean
    public PlatformTransactionManager transactionManager(DataSource dataSource) {
        return new DataSourceTransactionManager(dataSource);
    }

    @Bean
    public FilterRegistrationBean<OumvSandboxFilter> oumvSandboxFilter() {
        System.setProperty("oumv.sandbox.probeTable", "cert_probe");
        FilterRegistrationBean<OumvSandboxFilter> registration = new FilterRegistrationBean<>();
        registration.setFilter(new OumvSandboxFilter());
        registration.addUrlPatterns("/*");
        registration.setOrder(1);
        return registration;
    }

    @Bean
    public CommandLineRunner certProbeTable(JdbcTemplate jdbcTemplate) {
        return args -> jdbcTemplate.execute("CREATE TABLE IF NOT EXISTS cert_probe (probe_id TEXT)");
    }
}

package com.example.demo.sandbox;

import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestHeader;
import org.springframework.web.bind.annotation.RestController;

import java.util.Map;

/** The route the conformance sandbox case dispatches; it really writes a row. */
@RestController
public class SandboxProbeController {

    private final JdbcTemplate jdbcTemplate;

    public SandboxProbeController(JdbcTemplate jdbcTemplate) {
        this.jdbcTemplate = jdbcTemplate;
    }

    @PostMapping("/__oumv_sandbox_probe")
    public Map<String, Object> probe(@RequestHeader(value = "X-TokenSafe-Probe-Id", required = false) String probeId) {
        String id = probeId == null ? "" : probeId;
        jdbcTemplate.update("INSERT INTO cert_probe (probe_id) VALUES (?)", id);
        return Map.of("ok", true, "probeId", id);
    }
}

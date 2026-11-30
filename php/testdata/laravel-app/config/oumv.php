<?php

/*
 * TokenSafe OUMV sandbox configuration for the certification fixture.
 *
 * The middleware reads `oumv.sandbox_probe_table` to decide what to look for after
 * the rollback: a rollback nobody can observe is not evidence, so the probe row is
 * read on a fresh query.
 */
return [
    'sandbox_probe_table' => env('OUMV_SANDBOX_PROBE_TABLE', 'cert_probe'),
];

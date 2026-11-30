<?php

/*
 * Minimal Laravel 11 bootstrap for the certification fixture.
 *
 * The OUMV sidecar scans this project statically and never boots it; this file
 * exists so `php/certify.sh` can start a REAL Laravel application and let
 * oumv/verify dispatch GET /health to it. The response that comes back is what
 * makes the L4 trace evidence honest instead of fabricated.
 */

use Illuminate\Foundation\Application;
use Illuminate\Foundation\Configuration\Exceptions;
use Illuminate\Foundation\Configuration\Middleware;

return Application::configure(basePath: dirname(__DIR__))
    ->withRouting(
        web: __DIR__ . '/../routes/web.php',
        api: __DIR__ . '/../routes/api.php',
        health: '/up',
        then: function (): void {
            // Unprefixed (the conformance probe targets the root path) and lazy: the
            // table must exist outside the dry-run transaction, or the post-rollback
            // read would look for a table the rollback removed.
            try {
                \Illuminate\Support\Facades\DB::statement(
                    'CREATE TABLE IF NOT EXISTS cert_probe (probe_id TEXT)'
                );
            } catch (\Throwable $ignored) {
                // no database configured: the middleware reports not_applicable
            }
            \Illuminate\Support\Facades\Route::post('/__oumv_sandbox_probe', function (\Illuminate\Http\Request $request) {
                $probeId = (string) $request->header('X-TokenSafe-Probe-Id', '');
                \Illuminate\Support\Facades\DB::table('cert_probe')->insert(['probe_id' => $probeId]);
                return response()->json(['ok' => true, 'probeId' => $probeId]);
            });
        },
    )
    ->withMiddleware(function (Middleware $middleware): void {
        // A newer PHP than the framework officially supports emits E_WARNING when
        // the session interfaces are declared, and Laravel turns any warning into a
        // 500. The fixture serves stateless JSON, so the middleware masks warnings
        // and deprecations for this certification app only.
        $middleware->prepend(\App\Http\Middleware\QuietDeprecations::class);
        // §4.5: the dry-run filter rolls the request back on the application's own
        // connection and reports what it observed in X-TokenSafe-Rollback.
        $middleware->append(\App\Http\Middleware\OumvSandbox::class);
    })
    ->withExceptions(function (Exceptions $exceptions): void {
        //
    })
    ->create();

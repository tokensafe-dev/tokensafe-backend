<?php

namespace App\Http\Middleware;

use Closure;
use Illuminate\Http\Request;
use Illuminate\Support\Facades\DB;

/**
 * In-process dry-run sandbox for the OUMV `verify.sandboxRollback` capability.
 *
 * The PHP sidecar dispatches verify over HTTP, so rolling back the sidecar's own
 * connection would prove nothing about the verified request: the write happens in
 * the application's session. This middleware runs on the request, opens a
 * transaction on the application's own connection, lets the handler write, rolls
 * back and reports what it observed.
 *
 * Evidence contract (spec §4.5):
 *   X-TokenSafe-Rollback: verified | unverified | not_applicable
 *
 *   verified        DB::rollBack() succeeded and, when `oumv.sandbox_probe_table`
 *                   is configured, a fresh read sees no row for X-TokenSafe-Probe-Id
 *   unverified      the rollback threw, or the probe row survived it
 *   not_applicable  the connection cannot start a transaction (no default DB)
 *
 * Activation is header-gated (X-TokenSafe-Dry-Run: 1|true) and disabled in
 * production/staging unless TOKENSAFE_OUMV_ALLOW_DRY_RUN=1 is explicitly set;
 * without the header the request is untouched.
 *
 * Registration (Laravel 11 `bootstrap/app.php`):
 *   ->withMiddleware(fn ($middleware) => $middleware->append(\App\Http\Middleware\OumvSandbox::class))
 * Laravel 10: add the class to `app/Http/Kernel.php` `$middleware`.
 */
class OumvSandbox
{
    private const DRY_RUN_HEADER = 'X-TokenSafe-Dry-Run';
    private const ROLLBACK_HEADER = 'X-TokenSafe-Rollback';
    private const PROBE_ID_HEADER = 'X-TokenSafe-Probe-Id';

    public function handle(Request $request, Closure $next)
    {
        if (!$this->isDryRun($request)) {
            return $next($request);
        }

        try {
            DB::beginTransaction();
        } catch (\Throwable $cannotStart) {
            return $next($request)->header(self::ROLLBACK_HEADER, 'not_applicable');
        }

        $response = null;
        $failure = null;
        $faultOrigin = null;
        $deferredErr = null;
        try {
            if ($request->is('__oumv/sandbox-batch') && $request->isMethod('POST')) {
                $steps = $request->input('steps', []);
                $batchResults = [];
                foreach ($steps as $step) {
                    $target = trim((string) ($step['target'] ?? ''));
                    $parts = preg_split('/\s+/', $target, 2);
                    $method = count($parts) === 2 ? strtoupper($parts[0]) : 'GET';
                    $uri = count($parts) === 2 ? $parts[1] : ($parts[0] ?? '/');
                    $subReq = Request::create($uri, $method, is_array($step['payload'] ?? null) ? $step['payload'] : []);
                    $subReq->headers->set('Accept', 'application/json');
                    $subReq->headers->set(self::PROBE_ID_HEADER, (string) $request->header(self::PROBE_ID_HEADER, ''));
                    $subResp = app()->handle($subReq);
                    $sc = $subResp->getStatusCode();
                    $batchResults[] = [
                        'target' => $target,
                        'statusCode' => $sc,
                        'status' => $sc < 400 ? 'passed' : 'failed',
                        'responseBody' => $subResp->getContent(),
                    ];
                }
                $response = response()->json(['steps' => $batchResults, 'singleTransaction' => true]);
            } else {
                $response = $next($request);
            }
            // TS-INT-14: Check PostgreSQL deferred constraints before rollback
            try {
                if (DB::getDriverName() === 'pgsql') {
                    DB::statement('SET CONSTRAINTS ALL IMMEDIATE');
                }
            } catch (\Throwable $dEx) {
                $deferredErr = method_exists($dEx, 'getCode') ? (string) $dEx->getCode() : 'deferred_constraint';
            }
        } catch (\Throwable $error) {
            $failure = $error;
            $faultOrigin = str_contains($error->getFile(), 'OumvSandbox') ? 'sandbox' : 'application';
        }

        $verdict = $this->rollback($request);
        if ($failure !== null) {
            throw $failure;
        }

        $response = $response->header(self::ROLLBACK_HEADER, $verdict);
        if ($deferredErr !== null) {
            $response = $response->header('X-TokenSafe-Constraint-Violation', $deferredErr);
        }
        if ($faultOrigin !== null) {
            $response = $response->header('X-TokenSafe-Fault-Origin', $faultOrigin);
        }
        return $response;
    }

    /**
     * Rolls back and reports what was observed: a transaction rollback nobody can
     * see is not evidence, so a configured probe table is read on a fresh query.
     */
    private function rollback(Request $request): string
    {
        try {
            if (DB::transactionLevel() < 1) {
                // The handler ended the sandbox transaction itself, so its writes may be stored.
                return 'unverified';
            }
            DB::rollBack();
        } catch (\Throwable $rollbackFailed) {
            return 'unverified';
        }

        $probeTable = (string) config('oumv.sandbox_probe_table', '');
        $probeId = (string) $request->header(self::PROBE_ID_HEADER, '');
        if ($probeTable === '' || $probeId === '') {
            // The rollback was accepted and there is nothing else to observe.
            return 'verified';
        }

        try {
            $survived = DB::table($probeTable)->where('probe_id', $probeId)->exists();
        } catch (\Throwable $unreadable) {
            // A probe we cannot read is not evidence.
            return 'unverified';
        }
        return $survived ? 'unverified' : 'verified';
    }

    private function isDryRun(Request $request): bool
    {
        $raw = (string) $request->header(self::DRY_RUN_HEADER, '');
        if (!in_array(strtolower(trim($raw)), ['1', 'true', 'yes'], true)) {
            return false;
        }
        return $this->dryRunAllowed();
    }

    /**
     * A dry-run header is not an authentication boundary: in production/staging
     * any client could roll back its own writes while external side effects execute.
     * Require TOKENSAFE_OUMV_ALLOW_DRY_RUN=1 to allow dry-runs outside dev/test.
     */
    private function dryRunAllowed(): bool
    {
        $allow = getenv('TOKENSAFE_OUMV_ALLOW_DRY_RUN');
        if (is_string($allow) && in_array(strtolower(trim($allow)), ['1', 'true', 'yes'], true)) {
            return true;
        }
        if (function_exists('app')) {
            try {
                $app = app();
                if (is_object($app) && method_exists($app, 'environment')) {
                    if ($app->environment(['production', 'prod', 'staging', 'stage'])) {
                        return false;
                    }
                }
            } catch (\Throwable $ignored) {
                // Fall back to environment variable checks when no Laravel container is booted.
            }
        }
        foreach (['APP_ENV', 'ENVIRONMENT', 'LARAVEL_ENV'] as $var) {
            $value = getenv($var);
            if (!is_string($value) || trim($value) === '') {
                continue;
            }
            foreach (explode(',', $value) as $part) {
                $tier = strtolower(trim($part));
                if (in_array($tier, ['production', 'prod', 'staging', 'stage'], true)) {
                    return false;
                }
            }
        }
        return true;
    }
}

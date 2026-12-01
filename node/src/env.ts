import fs from 'node:fs';
import path from 'node:path';

/**
 * Deployment gate shared by every Node adapter (P0-2/P0-5).
 *
 * OUMV mounts an unauthenticated mutation surface, so a production deployment
 * must never get it by accident: outside a development tier the adapter mounts
 * only when an auth token is configured (the token then guards every call). A
 * tokenless remote peer is refused at the transport even in development.
 */

const PRODUCTION_NAMES = new Set(['production', 'prod', 'staging', 'stage']);
const DEVELOPMENT_NAMES = new Set(['development', 'dev', 'test', 'local', 'localhost']);

/** True when any of the conventional environment names marks production/staging. */
export function isProductionDeployment(env: NodeJS.ProcessEnv = process.env): boolean {
  for (const name of ['NODE_ENV', 'APP_ENV', 'ENVIRONMENT']) {
    const value = String(env[name] ?? '').trim().toLowerCase();
    if (value && PRODUCTION_NAMES.has(value)) return true;
  }
  return false;
}

/**
 * Development is opt-in, exactly like Go's `DetectEnvironment`: an unset tier is
 * production, not development. The launcher marker (`TOKENSAFE_OUMV_AUTOMOUNT=1`,
 * written by `tokensafe run-backend`) only names a tier when no tier variable is
 * set; an explicit `NODE_ENV=production` always wins.
 */
export function isDevelopmentDeployment(env: NodeJS.ProcessEnv = process.env): boolean {
  let tierSet = false;
  for (const name of ['NODE_ENV', 'APP_ENV', 'ENVIRONMENT']) {
    const value = String(env[name] ?? '').trim().toLowerCase();
    if (!value) continue;
    tierSet = true;
    if (DEVELOPMENT_NAMES.has(value)) return true;
  }
  if (tierSet) return false;
  return /^(1|true|yes|on)$/i.test(String(env.TOKENSAFE_OUMV_AUTOMOUNT ?? '').trim());
}

/**
 * Enabled = not explicitly disabled, and either a development tier or a token.
 * `TOKENSAFE_OUMV_ENABLED=true` cannot lift the token requirement outside a
 * development tier, and a missing tier variable stays fail-closed.
 */
export function oumvDeploymentAllowed(token: string, env: NodeJS.ProcessEnv = process.env): boolean {
  if (/^(0|false|no|off)$/i.test(String(env.TOKENSAFE_OUMV_ENABLED ?? '').trim())) return false;
  if (String(token ?? '').trim()) return true;
  return isDevelopmentDeployment(env);
}

/**
 * Side-effect-free commands the conformance suite and an honest "build failed"
 * answer rely on. Everything else a client asks to run must be configured.
 */
const DEFAULT_BUILD_ALLOWLIST = ['true', 'false'];

/** §14.3 allowlist: option, env, and <workspace>/.tokensafe/oumv.json build.allowlist. */
export function buildAllowlist(
  workspaceDir: string,
  configured: string[] = [],
  env: NodeJS.ProcessEnv = process.env
): string[] {
  const entries = [...DEFAULT_BUILD_ALLOWLIST, ...configured];
  entries.push(...String(env.TOKENSAFE_OUMV_BUILD_ALLOWLIST ?? '').split(','));
  try {
    const raw = fs.readFileSync(path.join(workspaceDir, '.tokensafe', 'oumv.json'), 'utf-8');
    const policy = JSON.parse(raw) as { build?: { allowlist?: unknown } };
    if (Array.isArray(policy?.build?.allowlist)) {
      entries.push(...policy.build.allowlist.map((entry) => String(entry)));
    }
  } catch {
    // No policy file (or an unreadable one) means only the configured entries apply.
  }
  return [...new Set(entries.map((entry) => entry.trim()).filter(Boolean))];
}

/** §14.3: a client-supplied build command runs only when the host allowlists it. */
export function buildCommandAllowed(
  command: string,
  workspaceDir: string,
  configured: string[] = [],
  env: NodeJS.ProcessEnv = process.env
): boolean {
  return buildAllowlist(workspaceDir, configured, env).includes(String(command ?? '').trim());
}

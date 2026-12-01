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

/** True when any of the conventional environment names marks production/staging. */
export function isProductionDeployment(env: NodeJS.ProcessEnv = process.env): boolean {
  for (const name of ['NODE_ENV', 'APP_ENV', 'ENVIRONMENT']) {
    const value = String(env[name] ?? '').trim().toLowerCase();
    if (value && PRODUCTION_NAMES.has(value)) return true;
  }
  return false;
}

/**
 * Enabled = not explicitly disabled, and either a development tier or a token.
 * `TOKENSAFE_OUMV_ENABLED=true` cannot lift the token requirement in production.
 */
export function oumvDeploymentAllowed(token: string, env: NodeJS.ProcessEnv = process.env): boolean {
  if (/^(0|false|no|off)$/i.test(String(env.TOKENSAFE_OUMV_ENABLED ?? '').trim())) return false;
  if (isProductionDeployment(env)) return Boolean(String(token ?? '').trim());
  return true;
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

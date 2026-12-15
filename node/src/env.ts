import fs from 'node:fs';
import os from 'node:os';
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
  if (isProductionDeployment(env)) return false;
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

export function repoBuildPolicyAllowed(env: NodeJS.ProcessEnv = process.env): boolean {
  const raw = String(env.TOKENSAFE_OUMV_ALLOW_REPO_BUILD ?? '').trim().toLowerCase();
  return raw === '1' || raw === 'true' || raw === 'yes';
}

function userPolicyPath(env: NodeJS.ProcessEnv = process.env): string {
  const home = String(env.TOKENSAFE_HOME ?? '').trim();
  return home ? path.join(home, 'oumv.json') : path.join(os.homedir(), '.tokensafe', 'oumv.json');
}

function readPolicyAllowlist(filePath: string): string[] {
  try {
    const raw = fs.readFileSync(filePath, 'utf-8');
    const policy = JSON.parse(raw) as { build?: { allowlist?: unknown } };
    if (Array.isArray(policy?.build?.allowlist)) {
      return policy.build.allowlist.map((entry) => String(entry));
    }
  } catch {
    // Missing or unreadable policy file.
  }
  return [];
}

/** §14.3 allowlist: option, env, user ~/.tokensafe/oumv.json, and opted-in .tokensafe/oumv.json. */
export function buildAllowlist(
  workspaceDir: string,
  configured: string[] = [],
  env: NodeJS.ProcessEnv = process.env
): string[] {
  const entries = [...DEFAULT_BUILD_ALLOWLIST, ...configured];
  entries.push(...String(env.TOKENSAFE_OUMV_BUILD_ALLOWLIST ?? '').split(','));
  entries.push(...readPolicyAllowlist(userPolicyPath(env)));
  if (repoBuildPolicyAllowed(env)) {
    entries.push(...readPolicyAllowlist(path.join(workspaceDir, '.tokensafe', 'oumv.json')));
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

export interface ProjectBuildCommand {
  command: string;
  argv?: string[];
  source: 'policy' | 'project';
}

export function tokenizeCommand(command: string): string[] {
  const tokens: string[] = [];
  let current = '';
  let inSingle = false;
  let inDouble = false;
  let escaped = false;
  let hasToken = false;
  for (let i = 0; i < command.length; i += 1) {
    const ch = command[i];
    if (escaped) {
      current += ch;
      escaped = false;
      hasToken = true;
      continue;
    }
    if (!inSingle && ch === '\\') {
      escaped = true;
      hasToken = true;
      continue;
    }
    if (!inDouble && ch === "'") {
      inSingle = !inSingle;
      hasToken = true;
      continue;
    }
    if (!inSingle && ch === '"') {
      inDouble = !inDouble;
      hasToken = true;
      continue;
    }
    if (!inSingle && !inDouble && /\s/.test(ch)) {
      if (hasToken) {
        tokens.push(current);
        current = '';
        hasToken = false;
      }
      continue;
    }
    current += ch;
    hasToken = true;
  }
  if (inSingle || inDouble || escaped) {
    throw new Error('Unterminated quote or escape in build command');
  }
  if (hasToken) tokens.push(current);
  return tokens;
}

function packageManager(workspaceDir: string): string {
  for (const [marker, manager] of [
    ['bun.lock', 'bun'],
    ['bun.lockb', 'bun'],
    ['pnpm-lock.yaml', 'pnpm'],
    ['yarn.lock', 'yarn'],
  ] as const) {
    if (fs.existsSync(path.join(workspaceDir, marker))) return manager;
  }
  return 'npm';
}

function shellJoin(argv: string[]): string {
  return argv
    .map((arg) => (/^[A-Za-z0-9_@%+=:,./-]+$/.test(arg) ? arg : `'${arg.replace(/'/g, `'\\''`)}'`))
    .join(' ');
}

function readDeclaredPolicyBuild(filePath: string): ProjectBuildCommand | null {
  try {
    const raw = fs.readFileSync(filePath, 'utf-8');
    const policy = JSON.parse(raw) as {
      commands?: { build?: unknown };
      build?: { command?: unknown };
    };
    const declared = policy?.commands?.build ?? policy?.build?.command;
    if (Array.isArray(declared)) {
      const argv = declared.map(String).filter((item) => item.trim());
      if (argv.length) return { command: shellJoin(argv), argv, source: 'policy' };
    }
    if (typeof declared === 'string' && declared.trim()) {
      const cmd = declared.trim();
      return { command: cmd, argv: tokenizeCommand(cmd), source: 'policy' };
    }
  } catch {
    // Missing or unreadable policy file.
  }
  return null;
}

/**
 * §14.3 default when the caller passes no command: what THIS project declared.
 *
 * Host/user-trusted policy `commands.build` wins (`~/.tokensafe/oumv.json`, or
 * opted-in `.tokensafe/oumv.json`); otherwise `package.json` `scripts.build` is run
 * through the lockfile's package manager, so `tsc && node build.js` keeps its
 * steps. Nothing declared means `null` and an honest skip — the adapter never
 * substitutes a tool TokenSafe prefers.
 */
export function projectBuildCommand(workspaceDir: string, env: NodeJS.ProcessEnv = process.env): ProjectBuildCommand | null {
  const userCmd = readDeclaredPolicyBuild(userPolicyPath(env));
  if (userCmd) return userCmd;
  if (repoBuildPolicyAllowed(env)) {
    const repoCmd = readDeclaredPolicyBuild(path.join(workspaceDir, '.tokensafe', 'oumv.json'));
    if (repoCmd) return repoCmd;
  }
  try {
    const pkg = JSON.parse(fs.readFileSync(path.join(workspaceDir, 'package.json'), 'utf-8')) as {
      scripts?: Record<string, unknown>;
    };
    if (typeof pkg?.scripts?.build === 'string' && String(pkg.scripts.build).trim()) {
      const argv = [packageManager(workspaceDir), 'run', 'build'];
      return { command: shellJoin(argv), argv, source: 'project' };
    }
  } catch {
    // No package.json: nothing declared.
  }
  return null;
}

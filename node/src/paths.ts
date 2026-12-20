import fs from 'node:fs';
import path from 'node:path';
import {
  PathJailError,
  resolveWorkspacePath as coreResolveWorkspacePath,
  splitSourceTarget,
} from 'tokensafe-oumv/runtime-core';
import { invalidParams, securityViolation } from './errors.js';

export { splitSourceTarget };

const ENV_ALLOWLIST = new Set(['.env.example', '.env.sample', '.env.template']);
const EXACT_BASENAMES = new Set([
  '.npmrc',
  '.pypirc',
  '.netrc',
  'credentials.json',
  'service_account.json',
  'secrets.json',
  'secrets.yaml',
  'secrets.yml',
]);
const KEY_PREFIXES = ['id_rsa', 'id_dsa', 'id_ecdsa', 'id_ed25519'];
const SENSITIVE_EXTS = ['.pem', '.key', '.p12', '.pfx', '.jks', '.keystore'];

export function isSensitivePath(filePath: string): boolean {
  const parts = filePath.replace(/\\/g, '/').split('/').filter(Boolean).map((p) => p.toLowerCase());
  if (parts.length === 0) return false;
  if (parts.includes('.git')) return true;
  for (let i = 0; i + 1 < parts.length; i++) {
    if (parts[i] === '.tokensafe' && parts[i + 1] === 'keys') return true;
  }
  const base = parts[parts.length - 1];
  if (base.startsWith('.env') && !ENV_ALLOWLIST.has(base)) return true;
  if (EXACT_BASENAMES.has(base)) return true;
  if (KEY_PREFIXES.some((prefix) => base.startsWith(prefix))) return true;
  if (SENSITIVE_EXTS.some((ext) => base.endsWith(ext))) return true;
  return false;
}

function resolveCanonicalPath(filePath: string): string | null {
  const abs = path.resolve(filePath);
  const tail: string[] = [];
  let cursor = abs;
  while (true) {
    let stat: fs.Stats | null = null;
    try {
      stat = fs.lstatSync(cursor);
    } catch {
      stat = null;
    }
    if (stat) {
      try {
        const real = fs.realpathSync(cursor);
        return tail.length ? path.join(real, ...tail.reverse()) : real;
      } catch {
        // Dangling symlink or loop: fail closed.
        return null;
      }
    }
    const parent = path.dirname(cursor);
    if (parent === cursor) return abs;
    tail.push(path.basename(cursor));
    cursor = parent;
  }
}

export function resolveWorkspacePath(inputPath: string, workspaceDir: string): string {
  const raw = String(inputPath ?? '').trim();
  if (!raw) {
    throw invalidParams('INVALID_PARAMS: path is required');
  }
  try {
    const resolved = coreResolveWorkspacePath(inputPath, workspaceDir);
    if (isSensitivePath(resolved) || isSensitivePath(raw)) {
      throw securityViolation(`SECURITY_VIOLATION: access to sensitive path blocked: ${inputPath}`, {
        reason: 'sensitive_path',
      });
    }
    return resolved;
  } catch (err: any) {
    if (err?.code === -32003 && err?.data?.reason) throw err;
    if (err instanceof PathJailError && err.code === -32602) {
      throw invalidParams(err.message);
    }
    // Re-check canonical path for template dotenv allowlist (.env.example/.sample/.template)
    // because pinned tokensafe-oumv@1.20.0 blocks them before 2df8bce.
    const wsReal = resolveCanonicalPath(workspaceDir);
    const candidate = path.isAbsolute(raw) ? path.resolve(raw) : path.resolve(workspaceDir, raw);
    const realTarget = resolveCanonicalPath(candidate);
    if (wsReal && realTarget) {
      const rel = path.relative(wsReal, realTarget);
      const inside = rel === '' || (!rel.startsWith('..') && !path.isAbsolute(rel));
      if (inside) {
        if (!isSensitivePath(realTarget) && !isSensitivePath(candidate)) {
          return realTarget;
        }
        throw securityViolation(String(err?.message ?? err), { reason: 'sensitive_path' });
      }
    }
    throw securityViolation(String(err?.message ?? err), { reason: 'path_traversal' });
  }
}

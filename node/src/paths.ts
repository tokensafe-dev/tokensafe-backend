import fs from 'node:fs';
import path from 'node:path';
import { securityViolation } from './errors.js';

const SENSITIVE =
  /(^|[\\/])(\.env(\..*)?|id_rsa|id_ed25519|\.npmrc|\.pypirc|credentials\.json|secrets\.ya?ml|[^\\/]*\.pem|[^\\/]*\.key)$/i;
// The key material under .tokensafe/keys is a credential file too.
const KEYS_DIR = /(^|[\\/])\.tokensafe[\\/]keys([\\/]|$)/i;
// VCS internals are executable surface: a write to .git/hooks/* runs on the next
// git command, so the jail refuses the directory rather than a filename list.
const VCS_INTERNAL = /(^|[\\/])\.git([\\/]|$)/i;

/**
 * Realpath jail (spec §4.6): every file operation is confined to the workspace,
 * symlinks are resolved first, credential files are refused. Runs before any other
 * guard, which is why the error is always `-32003`.
 */
/**
 * Real path of a path that may not exist yet, resolved one component at a time
 * with lstat so a *dangling* symlink is followed to its real target instead of
 * being re-appended lexically (`escape -> outside`, then `escape/new.ts`).
 */
function realpathSegments(resolved: string, seen: Set<string> = new Set()): string {
  const root = path.parse(resolved).root;
  const segments = path.relative(root, resolved).split(path.sep).filter(Boolean);
  let current = root;
  for (let index = 0; index < segments.length; index += 1) {
    const candidate = path.join(current, segments[index]);
    let info: fs.Stats | undefined;
    try {
      info = fs.lstatSync(candidate, { throwIfNoEntry: false });
    } catch (error: any) {
      throw securityViolation(
        `SECURITY_VIOLATION: cannot resolve ${JSON.stringify(resolved)}: ${error?.message ?? error}`
      );
    }
    if (!info) {
      // Missing tail: none of the remaining components can be a link.
      return path.join(candidate, ...segments.slice(index + 1));
    }
    if (!info.isSymbolicLink()) {
      current = candidate;
      continue;
    }
    try {
      current = fs.realpathSync(candidate);
    } catch (error: any) {
      if (error?.code !== 'ENOENT') {
        throw securityViolation(
          `SECURITY_VIOLATION: cannot resolve symlink ${JSON.stringify(candidate)}: ${error?.message ?? error}`
        );
      }
      // Dangling link: resolve its immediate target rather than the link path.
      if (seen.has(candidate)) {
        throw securityViolation(`SECURITY_VIOLATION: symlink loop blocked: ${JSON.stringify(candidate)}`);
      }
      seen.add(candidate);
      const raw = fs.readlinkSync(candidate);
      const target = path.isAbsolute(raw) ? path.normalize(raw) : path.resolve(path.dirname(candidate), raw);
      current = realpathSegments(target, seen);
    }
  }
  return path.resolve(current);
}

export function resolveWorkspacePath(inputPath: string, workspaceDir: string): string {
  let canonicalRoot = path.resolve(workspaceDir);
  try {
    if (fs.existsSync(canonicalRoot)) canonicalRoot = fs.realpathSync(canonicalRoot);
  } catch {}

  let resolved = path.isAbsolute(inputPath)
    ? path.resolve(inputPath)
    : path.resolve(canonicalRoot, inputPath);
  resolved = realpathSegments(resolved);

  const rootWithSep = canonicalRoot.endsWith(path.sep) ? canonicalRoot : canonicalRoot + path.sep;
  if (resolved !== canonicalRoot && !resolved.startsWith(rootWithSep)) {
    throw securityViolation(`SECURITY_VIOLATION: path traversal blocked: ${JSON.stringify(inputPath)} escapes the workspace`);
  }
  if (SENSITIVE.test(resolved)) {
    throw securityViolation(`SECURITY_VIOLATION: access to a credential file is blocked: ${JSON.stringify(inputPath)}`);
  }
  if (VCS_INTERNAL.test(resolved)) {
    throw securityViolation(`SECURITY_VIOLATION: access to VCS internals is blocked: ${JSON.stringify(inputPath)}`);
  }
  if (KEYS_DIR.test(resolved)) {
    throw securityViolation(`SECURITY_VIOLATION: access to a credential file is blocked: ${JSON.stringify(inputPath)}`);
  }
  return resolved;
}

/** Splits `"path#symbol"` into its parts (spec §4.1 target grammar). */
export function splitSourceTarget(target: string): { path: string; symbol?: string } {
  const [rawPath, symbol] = target.split('#');
  return { path: rawPath.trim(), symbol: symbol?.trim() || undefined };
}

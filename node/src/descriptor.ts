import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

/**
 * Workspace discovery registry (spec §9.2). One file per workspace, keyed by
 * profile, so a Vite frontend and this backend never overwrite each other.
 * Written 0600, outside the repository.
 */
export interface RuntimeDescriptor {
  type: 'backend';
  name: string;
  version: string;
  url: string;
  pid?: number;
  /** Canonical name (wire 1.11.0): the auth token this runtime requires. */
  authToken?: string;
  /** Legacy alias written beside it for one MINOR (§9.2). */
  sessionToken?: string;
  workspace?: string;
  capabilities: { observeLevels: string[]; transports: string[] };
  /**
   * Spec §7.4: a server runtime with a browser bridge tells agents where the page
   * side lives, so discovery does not need a second convention.
   */
  frontend?: { bridge: boolean; clientPath?: string };
  startedAt?: string;
}

export function descriptorPath(workspaceDir: string, home?: string): string {
  const root = process.env.TOKENSAFE_HOME || home || path.join(os.homedir(), '.tokensafe');
  const canonical = fs.existsSync(workspaceDir) ? fs.realpathSync(workspaceDir) : path.resolve(workspaceDir);
  const digest = crypto.createHash('sha256').update(canonical).digest('hex').slice(0, 16);
  return path.join(root, 'runtimes', `${digest}.json`);
}

function readRegistry(file: string): Record<string, unknown> {
  try {
    const raw = fs.readFileSync(file, 'utf-8');
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === 'object' ? parsed : {};
  } catch {
    return {};
  }
}

/**
 * Publishes the registry atomically: a same-directory temp file created 0600,
 * then rename(2). Writing in place left a window where the token-bearing
 * descriptor was readable under the old mode and a concurrent reader could see
 * half the JSON.
 */
function writeRegistry(file: string, registry: Record<string, unknown>): void {
  const directory = path.dirname(file);
  const temp = path.join(
    directory,
    `.tokensafe-${process.pid}-${crypto.randomBytes(4).toString('hex')}.tmp`
  );
  try {
    const fd = fs.openSync(temp, 'wx', 0o600);
    try {
      fs.writeFileSync(fd, JSON.stringify(registry, null, 2) + '\n', 'utf-8');
      fs.fsyncSync(fd);
    } finally {
      fs.closeSync(fd);
    }
    fs.chmodSync(temp, 0o600);
    fs.renameSync(temp, file);
  } catch (error) {
    try {
      fs.unlinkSync(temp);
    } catch {}
    throw error;
  }
}

function isPidAlive(pid: number): boolean {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (err: any) {
    return err?.code === 'EPERM';
  }
}

function withDescriptorLock<T>(file: string, fn: () => T): T {
  const lockPath = `${file}.lock`;
  fs.mkdirSync(path.dirname(lockPath), { recursive: true });
  const deadline = Date.now() + 2000;
  let acquired = false;
  while (!acquired) {
    try {
      const fd = fs.openSync(lockPath, 'wx', 0o600);
      try {
        fs.writeSync(fd, JSON.stringify({ pid: process.pid, startedAt: Date.now() }));
      } finally {
        fs.closeSync(fd);
      }
      acquired = true;
    } catch (err: any) {
      if (err?.code !== 'EEXIST') throw err;
      try {
        const info = JSON.parse(fs.readFileSync(lockPath, 'utf-8'));
        const age = Date.now() - Number(info?.startedAt || 0);
        if ((Number(info?.pid) && !isPidAlive(Number(info.pid))) || age > 10_000) {
          fs.rmSync(lockPath, { force: true });
          continue;
        }
      } catch {
        try {
          if (Date.now() - fs.statSync(lockPath).mtimeMs > 10_000) {
            fs.rmSync(lockPath, { force: true });
            continue;
          }
        } catch {}
      }
      if (Date.now() >= deadline) break;
      const until = Date.now() + 10;
      while (Date.now() < until) { /* brief spin */ }
    }
  }
  try {
    return fn();
  } finally {
    if (acquired) {
      try { fs.rmSync(lockPath, { force: true }); } catch {}
    }
  }
}

export function writeDescriptor(workspaceDir: string, descriptor: RuntimeDescriptor, home?: string): string {
  const file = descriptorPath(workspaceDir, home);
  fs.mkdirSync(path.dirname(file), { recursive: true });
  withDescriptorLock(file, () => {
    const registry = readRegistry(file);
    const entry = { ...descriptor, pid: process.pid };
    if (descriptor.authToken && !entry.sessionToken) entry.sessionToken = descriptor.authToken;
    registry.backend = entry;
    registry.workspaceRoot = fs.existsSync(workspaceDir) ? fs.realpathSync(workspaceDir) : path.resolve(workspaceDir);
    registry.pid = process.pid;
    registry.updatedAt = Date.now();
    writeRegistry(file, registry);
  });
  return file;
}

/** Removes only this profile's entry; a frontend entry keeps the file alive. */
export function deleteDescriptor(workspaceDir: string, home?: string): void {
  const file = descriptorPath(workspaceDir, home);
  withDescriptorLock(file, () => {
    const registry = readRegistry(file);
    if (Object.keys(registry).length === 0) return;
    const backendEntry = registry.backend as Record<string, unknown> | undefined;
    if (backendEntry && typeof backendEntry.pid === 'number' && backendEntry.pid !== process.pid) {
      return;
    }
    delete registry.backend;
    if (registry.frontend) {
      const fe = registry.frontend as Record<string, unknown>;
      if (typeof fe.pid === 'number') {
        registry.pid = fe.pid;
      } else {
        delete registry.pid;
      }
      registry.updatedAt = Date.now();
      writeRegistry(file, registry);
      return;
    }
    try {
      fs.unlinkSync(file);
    } catch {}
  });
}

import { describe, it, expect, beforeEach, afterEach } from 'vitest';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { deleteDescriptor, descriptorPath, writeDescriptor } from '../src/descriptor.js';

/**
 * Spec §9.2: the discovery registry is a per-workspace file, mode 0600, keyed by
 * profile. A writer preserves the other profile's entry (read-modify-write) and
 * removes only its own on shutdown.
 */
describe('discovery registry (§9.2)', () => {
  let workspace: string;
  let home: string;
  let previousHome: string | undefined;

  beforeEach(() => {
    previousHome = process.env.TOKENSAFE_HOME;
    delete process.env.TOKENSAFE_HOME;
    workspace = fs.mkdtempSync(path.join(os.tmpdir(), 'oumv-descriptor-ws-'));
    home = fs.mkdtempSync(path.join(os.tmpdir(), 'oumv-descriptor-home-'));
  });

  afterEach(() => {
    if (previousHome === undefined) delete process.env.TOKENSAFE_HOME;
    else process.env.TOKENSAFE_HOME = previousHome;
    fs.rmSync(workspace, { recursive: true, force: true });
    fs.rmSync(home, { recursive: true, force: true });
  });

  const seedFrontend = (file: string) => {
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(
      file,
      JSON.stringify({ workspaceRoot: fs.realpathSync(workspace), frontend: { type: 'frontend', name: 'fe' } }),
      { mode: 0o600 }
    );
  };

  it('writes a 0600 backend entry and preserves the frontend entry', () => {
    const file = descriptorPath(workspace, home);
    seedFrontend(file);

    writeDescriptor(
      workspace,
      {
        type: 'backend',
        name: 'tokensafe-node',
        version: '0.15.0',
        url: 'http://127.0.0.1:4100/__oumv/rpc',
        capabilities: { observeLevels: ['L0'], transports: ['http'] },
      },
      home
    );

    const registry = JSON.parse(fs.readFileSync(file, 'utf-8'));
    expect(registry.backend.url).toBe('http://127.0.0.1:4100/__oumv/rpc');
    expect(registry.frontend.name).toBe('fe');
    expect(registry.workspaceRoot).toBe(fs.realpathSync(workspace));
    expect(fs.statSync(file).mode & 0o777).toBe(0o600);
  });

  it('deletes only its own entry and keeps the sibling profile', () => {
    const file = descriptorPath(workspace, home);
    seedFrontend(file);
    writeDescriptor(
      workspace,
      {
        type: 'backend',
        name: 'tokensafe-node',
        version: '0.15.0',
        url: 'http://127.0.0.1:4100/__oumv/rpc',
        capabilities: { observeLevels: ['L0'], transports: ['http'] },
      },
      home
    );

    deleteDescriptor(workspace, home);

    const registry = JSON.parse(fs.readFileSync(file, 'utf-8'));
    expect(registry.backend).toBeUndefined();
    expect(registry.frontend.name).toBe('fe');
  });

  it('removes the file when no profile is left', () => {
    const file = descriptorPath(workspace, home);
    writeDescriptor(
      workspace,
      {
        type: 'backend',
        name: 'tokensafe-node',
        version: '0.15.0',
        url: 'http://127.0.0.1:4100/__oumv/rpc',
        capabilities: { observeLevels: ['L0'], transports: ['http'] },
      },
      home
    );

    deleteDescriptor(workspace, home);
    expect(fs.existsSync(file)).toBe(false);
  });
});

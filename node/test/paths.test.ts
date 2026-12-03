import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';
import { resolveWorkspacePath } from '../src/paths.js';

/** Real-path jail: credentials are refused, and a create cannot escape through a symlink. */
describe('workspace path jail', () => {
  const dirs: string[] = [];
  const tmp = (prefix: string) => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), prefix));
    dirs.push(dir);
    return dir;
  };
  afterEach(() => {
    for (const dir of dirs.splice(0)) fs.rmSync(dir, { recursive: true, force: true });
  });

  it('refuses a credential file even inside the workspace', () => {
    const root = tmp('oumv-jail-');
    fs.writeFileSync(path.join(root, '.env'), 'SECRET=1\n');
    expect(() => resolveWorkspacePath('.env', root)).toThrow(/credential/i);
  });

  it('refuses VCS internals, including executable hooks', () => {
    const root = tmp('oumv-jail-');
    expect(() => resolveWorkspacePath('.git/hooks/pre-commit', root)).toThrow(/VCS internals/i);
    expect(() => resolveWorkspacePath('sub/.git/config', root)).toThrow(/VCS internals/i);
  });

  it('refuses the whole golden credential set', () => {
    const root = tmp('oumv-jail-');
    for (const name of [
      '.env.local',
      'deploy.pem',
      'signing.key',
      '.npmrc',
      '.pypirc',
      'credentials.json',
      'secrets.yml',
      'secrets.yaml',
      '.tokensafe/keys/wire.pem',
    ]) {
      expect(() => resolveWorkspacePath(name, root), name).toThrow(/credential/i);
    }
  });

  it('refuses a create through a symlinked directory', () => {
    const root = tmp('oumv-jail-');
    const outside = tmp('oumv-outside-');
    fs.symlinkSync(outside, path.join(root, 'escape'));
    expect(() => resolveWorkspacePath('escape/new.ts', root)).toThrow(/escapes/i);
    expect(() => resolveWorkspacePath('escape/missing/new.ts', root)).toThrow(/escapes/i);
  });

  it('refuses a dangling symlink that points outside the workspace', () => {
    const root = tmp('oumv-jail-');
    const outside = tmp('oumv-outside-');
    fs.symlinkSync(path.join(outside, 'missing.ts'), path.join(root, 'dangling'));
    expect(() => resolveWorkspacePath('dangling', root)).toThrow(/escapes/i);
    expect(() => resolveWorkspacePath('dangling/child.ts', root)).toThrow(/escapes/i);
    expect(fs.existsSync(path.join(outside, 'missing.ts'))).toBe(false);
  });

  it('refuses a symlink whose target is a credential file inside the workspace', () => {
    const root = tmp('oumv-jail-');
    fs.writeFileSync(path.join(root, '.env'), 'SECRET=1\n');
    fs.symlinkSync(path.join(root, '.env'), path.join(root, 'alias.txt'));
    expect(() => resolveWorkspacePath('alias.txt', root)).toThrow(/credential/i);
  });

  it('still allows a normal create', () => {
    const root = tmp('oumv-jail-');
    expect(resolveWorkspacePath('src/new.ts', root)).toBe(
      path.join(fs.realpathSync(root), 'src', 'new.ts')
    );
  });
});

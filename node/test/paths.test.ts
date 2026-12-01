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

  it('refuses a create through a symlinked directory', () => {
    const root = tmp('oumv-jail-');
    const outside = tmp('oumv-outside-');
    fs.symlinkSync(outside, path.join(root, 'escape'));
    expect(() => resolveWorkspacePath('escape/new.ts', root)).toThrow(/escapes/i);
    expect(() => resolveWorkspacePath('escape/missing/new.ts', root)).toThrow(/escapes/i);
  });

  it('still allows a normal create', () => {
    const root = tmp('oumv-jail-');
    expect(resolveWorkspacePath('src/new.ts', root)).toBe(
      path.join(fs.realpathSync(root), 'src', 'new.ts')
    );
  });
});

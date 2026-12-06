import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { projectBuildCommand } from '../src/env.js';

describe('§14.3 project-declared build command', () => {
  let root = '';

  beforeEach(() => {
    root = fs.mkdtempSync(path.join(os.tmpdir(), 'oumv-node-build-'));
  });

  afterEach(() => {
    fs.rmSync(root, { recursive: true, force: true });
  });

  it('runs the declared script through the lockfile manager', () => {
    fs.writeFileSync(path.join(root, 'package.json'), JSON.stringify({ scripts: { build: 'tsc && node build.js' } }));
    fs.writeFileSync(path.join(root, 'pnpm-lock.yaml'), '');
    expect(projectBuildCommand(root)).toEqual({ command: 'pnpm run build', source: 'project' });
  });

  it('lets the workspace policy win', () => {
    fs.mkdirSync(path.join(root, '.tokensafe'), { recursive: true });
    fs.writeFileSync(
      path.join(root, '.tokensafe', 'oumv.json'),
      JSON.stringify({ commands: { build: ['echo', 'policy-build'] } })
    );
    fs.writeFileSync(path.join(root, 'package.json'), JSON.stringify({ scripts: { build: 'tsc' } }));
    expect(projectBuildCommand(root)).toEqual({ command: 'echo policy-build', source: 'policy' });
  });

  it('accepts the legacy build.command string', () => {
    fs.mkdirSync(path.join(root, '.tokensafe'), { recursive: true });
    fs.writeFileSync(path.join(root, '.tokensafe', 'oumv.json'), JSON.stringify({ build: { command: 'make build' } }));
    expect(projectBuildCommand(root)).toEqual({ command: 'make build', source: 'policy' });
  });

  it('declares nothing when there is no build script', () => {
    fs.writeFileSync(path.join(root, 'package.json'), JSON.stringify({ scripts: { test: 'vitest run' } }));
    expect(projectBuildCommand(root)).toBeNull();
  });
});

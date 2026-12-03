import { PassThrough } from 'node:stream';
import { afterEach, describe, expect, it } from 'vitest';
import { OumvRuntime, attachStdio } from '../src/index.js';
import { createWorkspace, type Workspace } from './helpers/workspace.js';

const waitFor = async (predicate: () => boolean, timeout = 2000) => {
  const started = Date.now();
  while (!predicate()) {
    if (Date.now() - started > timeout) throw new Error('timed out waiting for stdio output');
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
};

describe('stdio transport (§2.5)', () => {
  let workspace: Workspace | undefined;

  afterEach(() => {
    workspace?.cleanup();
    workspace = undefined;
  });

  it('answers requests in order, skips notifications and reports parse errors', async () => {
    workspace = createWorkspace();
    const runtime = new OumvRuntime({ workspaceDir: workspace.dir });
    runtime.setTransports(['stdio']);
    const input = new PassThrough();
    const output = new PassThrough();
    const lines: any[] = [];
    output.on('data', (chunk) => {
      for (const line of String(chunk).split('\n').filter(Boolean)) lines.push(JSON.parse(line));
    });
    const attachment = attachStdio(runtime, { input, output });

    try {
      input.write(JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'oumv/handshake', params: {} }) + '\n');
      await waitFor(() => lines.length === 1);
      expect(lines[0].result.profile).toBe('backend');
      const sessionId = lines[0].result.sessionId;

      input.write(
        JSON.stringify({ jsonrpc: '2.0', id: 2, method: 'oumv/observe', params: { level: 'L0', sessionId } }) +
          '\n'
      );
      await waitFor(() => lines.length === 2);
      expect(lines[1].result.level).toBe('L0');

      // A notification gets no frame; the following parse error must be reply #3.
      input.write(JSON.stringify({ jsonrpc: '2.0', method: 'oumv/observe', params: { level: 'L0' } }) + '\n');
      input.write('{not json}\n');
      await waitFor(() => lines.length === 3);
      expect(lines[2].error.code).toBe(-32700);

      await new Promise((resolve) => setTimeout(resolve, 50));
      expect(lines).toHaveLength(3);
    } finally {
      attachment.close();
      await runtime.dispose();
    }
  });

  it('accepts a batch line and drops notification entries', async () => {
    workspace = createWorkspace();
    const runtime = new OumvRuntime({ workspaceDir: workspace.dir });
    runtime.setTransports(['stdio']);
    const input = new PassThrough();
    const output = new PassThrough();
    const lines: any[] = [];
    output.on('data', (chunk) => {
      for (const line of String(chunk).split('\n').filter(Boolean)) lines.push(JSON.parse(line));
    });
    const attachment = attachStdio(runtime, { input, output });

    try {
      // Wire 1.11.0: establish the session first — a metered runtime refuses
      // stateless calls, and a batch cannot learn an id issued inside itself.
      input.write(JSON.stringify({ jsonrpc: '2.0', id: 'session', method: 'oumv/handshake', params: {} }) + '\n');
      await waitFor(() => lines.length === 1);
      const sessionId = lines[0].result.sessionId;
      input.write(
        JSON.stringify([
          { jsonrpc: '2.0', id: 1, method: 'oumv/observe', params: { level: 'L0', sessionId } },
          { jsonrpc: '2.0', method: 'oumv/observe', params: { level: 'L0', sessionId } },
          { jsonrpc: '2.0', id: 2, method: 'oumv/observe', params: { level: 'L0', sessionId } },
        ]) + '\n'
      );
      await waitFor(() => lines.length === 2);
      expect(Array.isArray(lines[1])).toBe(true);
      expect(lines[1]).toHaveLength(2);
      expect(lines[1][0].id).toBe(1);
      expect(lines[1][1].result.level).toBe('L0');
    } finally {
      attachment.close();
      await runtime.dispose();
    }
  });

  it('cancels an in-flight build instead of queueing the cancel behind it', async () => {
    workspace = createWorkspace();
    const runtime = new OumvRuntime({ workspaceDir: workspace.dir, buildCommand: 'sleep 5' });
    runtime.setTransports(['stdio']);
    const input = new PassThrough();
    const output = new PassThrough();
    const lines: any[] = [];
    output.on('data', (chunk) => {
      for (const line of String(chunk).split('\n').filter(Boolean)) lines.push(JSON.parse(line));
    });
    const attachment = attachStdio(runtime, { input, output });

    try {
      input.write(JSON.stringify({ jsonrpc: '2.0', id: 'session', method: 'oumv/handshake', params: {} }) + '\n');
      await waitFor(() => lines.length === 1);
      const sessionId = lines[0].result.sessionId;

      // Both lines land in one chunk. A serial stdio queue would hold the
      // cancel until the build finished and answer cancelled=false for a
      // request that is still building.
      input.write(
        [
          JSON.stringify({
            jsonrpc: '2.0',
            id: 'build-1',
            method: 'oumv/build',
            params: { sessionId, requestId: 'op-1' },
          }),
          JSON.stringify({
            jsonrpc: '2.0',
            id: 'cancel-1',
            method: 'oumv/cancel',
            params: { sessionId, requestId: 'op-1' },
          }),
          '',
        ].join('\n')
      );
      await waitFor(() => lines.length === 3);
      const byId = new Map(lines.map((frame) => [frame.id, frame]));
      expect(byId.get('cancel-1').result).toEqual({ cancelled: true, requestId: 'op-1' });
      expect(byId.get('build-1').error?.code).toBe(-32008);
      expect(byId.get('build-1').error?.data?.reason).toBe('cancelled');

      // A cancel for an already-finished request still answers honestly.
      input.write(
        JSON.stringify({
          jsonrpc: '2.0',
          id: 'cancel-2',
          method: 'oumv/cancel',
          params: { sessionId, requestId: 'op-1' },
        }) + '\n'
      );
      await waitFor(() => lines.some((frame) => frame.id === 'cancel-2'));
      const late = lines.find((frame) => frame.id === 'cancel-2');
      expect(late.result).toEqual({ cancelled: false, requestId: 'op-1', finished: true });
    } finally {
      attachment.close();
      await runtime.dispose();
    }
  });
});

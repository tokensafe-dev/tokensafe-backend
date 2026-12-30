import { afterEach, describe, expect, it } from 'vitest';
import express from 'express';
import type { AddressInfo } from 'node:net';
import type { Server } from 'node:http';
import { OumvRuntime, mountTokensafe } from '../src/index.js';
import { createHttpHandler } from '../src/transport/http.js';
import { Readable } from 'node:stream';

/**
 * Spec §12 transport auth: a configured token is never optional (no fail-open),
 * and SSE follows the same rule as the RPC POST.
 */
describe('transport auth', () => {
  let cleanup: (() => Promise<void>) | undefined;
  afterEach(async () => {
    await cleanup?.();
    cleanup = undefined;
  });

  async function start(options: { authToken?: string; requireAuth?: boolean }) {
    const app = express();
    app.use(express.json());
    const runtime = new OumvRuntime({ workspaceDir: process.cwd(), authToken: options.authToken });
    const adapter = mountTokensafe(app, { runtime, requireAuth: options.requireAuth });
    const server: Server = app.listen(0, '127.0.0.1');
    await new Promise<void>((resolve) => server.once('listening', resolve));
    const port = (server.address() as AddressInfo).port;
    cleanup = async () => {
      await adapter.dispose();
      await new Promise<void>((resolve) => server.close(() => resolve()));
    };
    return {
      rpcUrl: `http://127.0.0.1:${port}/__oumv/rpc`,
      eventsUrl: `http://127.0.0.1:${port}/__oumv/events`,
    };
  }

  const observe = (headers: Record<string, string> = {}, url: string) =>
    fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...headers },
      body: JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'oumv/observe', params: { level: 'L0' } }),
    });

  it('stays open on loopback when no token is configured', async () => {
    const live = await start({});
    expect((await observe({}, live.rpcUrl)).status).toBe(200);
  });

  it('requires a configured token even without requireAuth (fail closed)', async () => {
    const live = await start({ authToken: 'secret-token' });

    const missing = await observe({}, live.rpcUrl);
    expect(missing.status).toBe(401);
    expect(((await missing.json()) as any).error.code).toBe(-32007);

    const invalid = await observe({ 'X-OUMV-Session-Token': 'nope' }, live.rpcUrl);
    expect(invalid.status).toBe(401);

    const wrongScheme = await observe({ Authorization: 'Basic c2VjcmV0LXRva2Vu' }, live.rpcUrl);
    expect(wrongScheme.status).toBe(401);
  });

  it('dispatches the request that carries the token', async () => {
    const live = await start({ authToken: 'secret-token' });
    expect((await observe({ 'X-OUMV-Session-Token': 'secret-token' }, live.rpcUrl)).status).toBe(200);
    expect((await observe({ Authorization: 'Bearer secret-token' }, live.rpcUrl)).status).toBe(200);
  });

  it('refuses the SSE stream without a credential', async () => {
    const live = await start({ authToken: 'secret-token' });
    const refused = await fetch(live.eventsUrl);
    expect(refused.status).toBe(401);
    expect(((await refused.json()) as any).error.code).toBe(-32007);
  });

  it('requireAuth without a token refuses everything (no credential to compare)', async () => {
    const live = await start({ requireAuth: true });
    expect((await observe({}, live.rpcUrl)).status).toBe(401);
  });

  it('falls through blank X-OUMV-Auth-Token to a valid Bearer token', async () => {
    const live = await start({ authToken: 'secret-token' });
    const res = await observe(
      { 'X-OUMV-Auth-Token': '   ', Authorization: 'Bearer secret-token' },
      live.rpcUrl
    );
    expect(res.status).toBe(200);
  });

  it('returns data.reason token_required_non_loopback for remote peer without token', async () => {
    const runtime = new OumvRuntime({ workspaceDir: process.cwd() });
    const handler = createHttpHandler({ runtime });
    const req = Object.assign(Readable.from(['{}']), {
      method: 'POST',
      url: '/__oumv/rpc',
      headers: { host: '127.0.0.1:3000', 'content-type': 'application/json' },
      socket: { remoteAddress: '10.0.0.5' },
    }) as any;
    let body = '';
    const res = {
      statusCode: 0,
      setHeader() {},
      on() {},
      end(chunk?: string) {
        body = String(chunk ?? '');
      },
    } as any;
    await handler(req, res);
    expect(res.statusCode).toBe(403);
    const parsed = JSON.parse(body);
    expect(parsed.error.code).toBe(-32007);
    expect(parsed.error.data.reason).toBe('token_required_non_loopback');
  });

  it('returns 413 and destroys request stream when body exceeds maxBodyBytes', async () => {
    const runtime = new OumvRuntime({ workspaceDir: process.cwd() });
    const handler = createHttpHandler({ runtime, maxBodyBytes: 16 });
    let destroyed = false;
    let finishCb: (() => void) | undefined;
    const req = Object.assign(Readable.from([Buffer.alloc(64, 'a')]), {
      method: 'POST',
      url: '/__oumv/rpc',
      headers: { host: '127.0.0.1:3000', 'content-type': 'application/json', 'content-length': '64' },
      socket: { remoteAddress: '127.0.0.1' },
      destroy() {
        destroyed = true;
      },
    }) as any;
    const res = {
      statusCode: 0,
      setHeader() {},
      on(event: string, cb: () => void) {
        if (event === 'finish') finishCb = cb;
      },
      end() {
        finishCb?.();
      },
    } as any;
    await handler(req, res);
    expect(res.statusCode).toBe(413);
    expect(destroyed).toBe(true);
  });

  it('returns 413 for oversized pre-parsed req.body even with small Content-Length (compressed request)', async () => {
    const runtime = new OumvRuntime({ workspaceDir: process.cwd() });
    const handler = createHttpHandler({ runtime, maxBodyBytes: 32 });
    let destroyed = false;
    let finishCb: (() => void) | undefined;
    const req = {
      method: 'POST',
      url: '/__oumv/rpc',
      body: { jsonrpc: '2.0', id: 1, method: 'oumv/observe', params: { pad: 'x'.repeat(200) } },
      headers: {
        host: '127.0.0.1:3000',
        'content-type': 'application/json',
        'content-encoding': 'gzip',
        'content-length': '20',
      },
      socket: { remoteAddress: '127.0.0.1' },
      destroy() {
        destroyed = true;
      },
    } as any;
    const res = {
      statusCode: 0,
      setHeader() {},
      on(event: string, cb: () => void) {
        if (event === 'finish') finishCb = cb;
      },
      end() {
        finishCb?.();
      },
    } as any;
    await handler(req, res);
    expect(res.statusCode).toBe(413);
    expect(destroyed).toBe(true);
  });
});

import { afterEach, describe, expect, it } from 'vitest';
import express from 'express';
import type { AddressInfo } from 'node:net';
import type { Server } from 'node:http';
import { OumvRuntime, mountTokensafe } from '../src/index.js';
import { createHttpHandler, isLoopbackRequest } from '../src/transport/http.js';
import { createFetchHandlers } from '../src/transport/fetch.js';
import { createNextBridgeHandlers } from '../src/browser/handlers.js';

/**
 * P0-5: a production deployment must not mount an unauthenticated OUMV surface,
 * and a tokenless transport must refuse a non-loopback peer.
 */
describe('deployment gate', () => {
  const saved = new Map<string, string | undefined>();
  const clear = (name: string) => {
    if (!saved.has(name)) saved.set(name, process.env[name]);
    delete process.env[name];
  };
  const set = (name: string, value: string) => {
    if (!saved.has(name)) saved.set(name, process.env[name]);
    process.env[name] = value;
  };
  afterEach(() => {
    for (const [name, value] of saved) {
      if (value === undefined) delete process.env[name];
      else process.env[name] = value;
    }
    saved.clear();
  });

  let cleanup: (() => Promise<void>) | undefined;
  afterEach(async () => {
    await cleanup?.();
    cleanup = undefined;
  });

  async function start(authToken?: string) {
    const app = express();
    app.use(express.json());
    const runtime = new OumvRuntime({ workspaceDir: process.cwd(), authToken });
    const adapter = mountTokensafe(app, { runtime });
    const server: Server = app.listen(0, '127.0.0.1');
    await new Promise<void>((resolve) => server.once('listening', resolve));
    const port = (server.address() as AddressInfo).port;
    cleanup = async () => {
      await adapter.dispose();
      await new Promise<void>((resolve) => server.close(() => resolve()));
    };
    return `http://127.0.0.1:${port}/__oumv/rpc`;
  }

  const observe = (url: string, headers: Record<string, string> = {}) =>
    fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...headers },
      body: JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'oumv/observe', params: { level: 'L0' } }),
    });

  it('mounts nothing in production without a token', async () => {
    set('NODE_ENV', 'production');
    clear('TOKENSAFE_OUMV_AUTH_TOKEN');
    clear('TOKENSAFE_OUMV_ENABLED');
    const url = await start();
    expect((await observe(url)).status).toBe(404);
  });

  it('mounts in production once a token is configured, and still requires it', async () => {
    set('NODE_ENV', 'production');
    clear('TOKENSAFE_OUMV_AUTH_TOKEN');
    const url = await start('session-secret');
    expect((await observe(url)).status).toBe(401);
    expect((await observe(url, { 'X-OUMV-Session-Token': 'session-secret' })).status).toBe(200);
  });

  it('honours TOKENSAFE_OUMV_ENABLED=false in development', async () => {
    set('NODE_ENV', 'development');
    set('TOKENSAFE_OUMV_ENABLED', 'false');
    const url = await start();
    expect((await observe(url)).status).toBe(404);
  });

  it('keeps the zero-config development path working', async () => {
    set('NODE_ENV', 'development');
    clear('TOKENSAFE_OUMV_ENABLED');
    const url = await start();
    expect((await observe(url)).status).toBe(200);
  });

  it('refuses a tokenless non-loopback peer at the transport', async () => {
    const runtime = new OumvRuntime({ workspaceDir: process.cwd() });
    const handler = createHttpHandler({ runtime });
    const call = async (remoteAddress: string) => {
      const request: any = {
        originalUrl: '/__oumv/rpc',
        url: '/__oumv/rpc',
        method: 'POST',
        headers: { host: '127.0.0.1:8080', 'content-type': 'application/json' },
        socket: { remoteAddress },
        body: { jsonrpc: '2.0', id: 1, method: 'oumv/handshake', params: {} },
      };
      const response: any = {
        statusCode: 0,
        headers: {} as Record<string, string>,
        setHeader(name: string, value: string) {
          this.headers[name] = value;
        },
        end() {},
      };
      await handler(request, response);
      return response.statusCode;
    };
    expect(await call('203.0.113.9')).toBe(403);
    expect(isLoopbackRequest({ socket: { remoteAddress: '203.0.113.9' } } as any)).toBe(false);
    expect(await call('127.0.0.1')).toBe(200);
  });

  it('stays closed when no tier variable is set', async () => {
    clear('NODE_ENV');
    clear('APP_ENV');
    clear('ENVIRONMENT');
    clear('TOKENSAFE_OUMV_AUTOMOUNT');
    clear('TOKENSAFE_OUMV_ENABLED');
    clear('TOKENSAFE_OUMV_AUTH_TOKEN');
    const url = await start();
    expect((await observe(url)).status).toBe(404);
  });

  it('honours the launcher marker only when no tier is set', async () => {
    clear('NODE_ENV');
    clear('APP_ENV');
    clear('ENVIRONMENT');
    set('TOKENSAFE_OUMV_AUTOMOUNT', '1');
    clear('TOKENSAFE_OUMV_ENABLED');
    clear('TOKENSAFE_OUMV_AUTH_TOKEN');
    const url = await start();
    expect((await observe(url)).status).toBe(200);
  });

  it('an explicit production tier wins over the launcher marker', async () => {
    set('NODE_ENV', 'production');
    set('APP_ENV', 'production');
    set('TOKENSAFE_OUMV_AUTOMOUNT', '1');
    clear('TOKENSAFE_OUMV_AUTH_TOKEN');
    const url = await start();
    expect((await observe(url)).status).toBe(404);
  });

  it('refuses a tokenless non-loopback peer at the fetch binding (Bun/Elysia)', async () => {
    set('NODE_ENV', 'development');
    const runtime = new OumvRuntime({ workspaceDir: process.cwd() });
    const handlers = createFetchHandlers({ runtime });
    const call = (remoteAddress?: string) =>
      handlers.POST(
        new Request('http://127.0.0.1:3000/__oumv/rpc', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', Host: '127.0.0.1:3000' },
          body: JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'oumv/handshake', params: {} }),
        }),
        remoteAddress
      );
    expect((await call('203.0.113.9')).status).toBe(403);
    expect((await call('198.51.100.7')).status).toBe(403);
    expect((await call('127.0.0.1')).status).toBe(200);
    expect((await call('::1')).status).toBe(200);
    // No peer info = in-process caller (Next Route Handler): still allowed.
    expect((await call()).status).toBe(200);
  });

  it('accepts a remote peer once a token is configured, and still requires it', async () => {
    set('NODE_ENV', 'development');
    const runtime = new OumvRuntime({ workspaceDir: process.cwd(), authToken: 'peer-secret' });
    const handlers = createFetchHandlers({ runtime });
    const request = (auth?: string) =>
      new Request('http://127.0.0.1:3000/__oumv/rpc', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Host: '127.0.0.1:3000',
          ...(auth ? { 'X-OUMV-Auth-Token': auth } : {}),
        },
        body: JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'oumv/handshake', params: {} }),
      });
    expect((await handlers.POST(request(), '203.0.113.9')).status).toBe(401);
    expect((await handlers.POST(request('peer-secret'), '203.0.113.9')).status).toBe(200);
  });

  it('the browser bridge is fail-closed when no tier is set', async () => {
    clear('NODE_ENV');
    clear('APP_ENV');
    clear('ENVIRONMENT');
    clear('TOKENSAFE_OUMV_AUTOMOUNT');
    clear('TOKENSAFE_OUMV_ENABLED');
    const make = () => createNextBridgeHandlers({ workspaceDir: process.cwd(), clientCode: 'export {};' });
    const request = new Request('http://127.0.0.1:3000/api/tokensafe/bridge?client=1');
    expect((await make().GET(request)).status).toBe(404);

    set('NODE_ENV', 'development');
    expect((await make().GET(request)).status).toBe(200);
  });

  it('refuses mixed production + development env variables (NODE_ENV=production wins)', async () => {
    set('NODE_ENV', 'production');
    set('APP_ENV', 'development');
    clear('TOKENSAFE_OUMV_AUTH_TOKEN');
    clear('TOKENSAFE_OUMV_ENABLED');
    const url = await start();
    expect((await observe(url)).status).toBe(404);
  });
});

import { afterEach, describe, expect, it } from 'vitest';
import express from 'express';
import Fastify from 'fastify';
import http, { type Server } from 'node:http';
import type { AddressInfo } from 'node:net';
import WebSocket from 'ws';
import {
  BridgeBroker,
  OumvRuntime,
  createNextBridgeHandlers,
  createNextRouteHandlers,
  createOriginPolicy,
  isLoopbackHostname,
  mountTokensafe,
  registerTokensafe,
} from '../src/index.js';

/**
 * Cross-site guard: a page the developer visits must not drive OUMV on localhost
 * (foreign Origin) nor reach it through DNS rebinding (foreign Host, no token).
 */
describe('origin policy helper', () => {
  it('classifies loopback host names', () => {
    for (const host of ['localhost', 'app.localhost', '127.0.0.1', '127.9.8.7', '[::1]', '::1', 'LOCALHOST']) {
      expect(isLoopbackHostname(host)).toBe(true);
    }
    for (const host of ['evil.example', 'localhost.evil.example', '128.0.0.1', '127.0.0.1.evil.example', '10.0.0.1']) {
      expect(isLoopbackHostname(host)).toBe(false);
    }
  });

  it('judges origins and hosts per the shared contract', () => {
    const policy = createOriginPolicy({ env: {}, allowedOrigins: ['https://ide.example/'], allowedHosts: ['dev.box'] });
    expect(policy.check(undefined, '127.0.0.1:3000')).toEqual({ ok: true });
    expect(policy.check('http://localhost:5173', 'localhost:3000')).toEqual({ ok: true, origin: 'http://localhost:5173' });
    // HTTP/1.1 always carries Host; a request without one is not trusted.
    expect(policy.check('https://[::1]:8443', undefined)).toEqual({ ok: false, reason: 'host_not_allowed' });
    expect(policy.check('https://ide.example', '127.0.0.1').ok).toBe(true);
    expect(policy.check('https://evil.example', '127.0.0.1').ok).toBe(false);
    expect(policy.check('null', '127.0.0.1').ok).toBe(false);
    expect(policy.check('file://localhost', '127.0.0.1').ok).toBe(false);
    expect(policy.check(undefined, 'evil.example:3000')).toEqual({ ok: false, reason: 'host_not_allowed' });
    expect(policy.check(undefined, 'dev.box:3000').ok).toBe(true);
    // A configured token skips the Host check (a rebinding page cannot know it).
    expect(createOriginPolicy({ env: {}, token: 't' }).check(undefined, 'evil.example').ok).toBe(true);
  });

  it('reads OUMV_ALLOWED_ORIGINS / OUMV_ALLOWED_HOSTS and ignores *', () => {
    const policy = createOriginPolicy({
      env: { OUMV_ALLOWED_ORIGINS: ' https://a.example , *, ', OUMV_ALLOWED_HOSTS: 'b.example ,' },
    });
    expect([...policy.allowedOrigins]).toEqual(['https://a.example']);
    expect(policy.check('https://a.example', 'b.example:80').ok).toBe(true);
    expect(policy.check('https://c.example', '127.0.0.1').ok).toBe(false);
  });
});

interface RawResponse {
  status: number;
  headers: http.IncomingHttpHeaders;
  body: string;
}

/** node:http so the test controls Origin and Host exactly (fetch forbids Host). */
function raw(url: string, method: string, headers: Record<string, string>, body?: string): Promise<RawResponse> {
  return new Promise((resolve, reject) => {
    const req = http.request(url, { method, headers }, (res) => {
      if (String(res.headers['content-type'] ?? '').startsWith('text/event-stream')) {
        resolve({ status: res.statusCode ?? 0, headers: res.headers, body: '' });
        res.destroy();
        return;
      }
      let text = '';
      res.on('data', (chunk) => (text += chunk));
      res.on('end', () => resolve({ status: res.statusCode ?? 0, headers: res.headers, body: text }));
    });
    req.on('error', reject);
    if (body) req.write(body);
    req.end();
  });
}

const HANDSHAKE = JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'oumv/handshake', params: {} });
const post = (url: string, headers: Record<string, string> = {}) =>
  raw(url, 'POST', { 'Content-Type': 'application/json', ...headers }, HANDSHAKE);

function upgrade(url: string, headers: Record<string, string>): Promise<number> {
  return new Promise((resolve) => {
    const ws = new WebSocket(url, { headers });
    ws.on('open', () => {
      ws.close();
      resolve(101);
    });
    ws.on('unexpected-response', (_req, res) => {
      resolve(res.statusCode ?? 0);
      res.destroy();
    });
    ws.on('error', () => resolve(-1));
  });
}

describe('Express binding cross-site guard', () => {
  let cleanup: (() => Promise<void>) | undefined;
  afterEach(async () => {
    await cleanup?.();
    cleanup = undefined;
  });

  async function start(options: { authToken?: string; allowedOrigins?: string[] } = {}) {
    const app = express();
    app.use(express.json());
    const runtime = new OumvRuntime({ workspaceDir: process.cwd(), authToken: options.authToken });
    const adapter = mountTokensafe(app, { runtime, allowedOrigins: options.allowedOrigins });
    const server: Server = app.listen(0, '127.0.0.1');
    await new Promise<void>((resolve) => server.once('listening', resolve));
    const ws = adapter.attachWebSocket(server);
    const port = (server.address() as AddressInfo).port;
    cleanup = async () => {
      await ws.close();
      await adapter.dispose();
      server.closeAllConnections?.();
      await new Promise<void>((resolve) => server.close(() => resolve()));
    };
    return {
      rpcUrl: `http://127.0.0.1:${port}/__oumv/rpc`,
      eventsUrl: `http://127.0.0.1:${port}/__oumv/events`,
      wsUrl: `ws://127.0.0.1:${port}/__oumv/rpc`,
    };
  }

  const EVIL = { Origin: 'https://evil.example' };

  it('refuses a foreign origin on POST, OPTIONS, SSE and the WS upgrade', async () => {
    const live = await start();
    for (const res of [
      await post(live.rpcUrl, EVIL),
      await raw(live.rpcUrl, 'OPTIONS', { ...EVIL, 'Access-Control-Request-Method': 'POST' }),
      await raw(live.eventsUrl, 'GET', EVIL),
    ]) {
      expect(res.status).toBe(403);
      expect(res.headers['access-control-allow-origin']).toBeUndefined();
    }
    expect(await upgrade(live.wsUrl, EVIL)).toBe(403);
  });

  it('refuses the null origin', async () => {
    const live = await start();
    expect((await post(live.rpcUrl, { Origin: 'null' })).status).toBe(403);
    expect(await upgrade(live.wsUrl, { Origin: 'null' })).toBe(403);
  });

  it('accepts and reflects a loopback origin, never *', async () => {
    const live = await start();
    const res = await post(live.rpcUrl, { Origin: 'http://localhost:5173' });
    expect(res.status).toBe(200);
    expect(res.headers['access-control-allow-origin']).toBe('http://localhost:5173');
    expect(res.headers.vary).toContain('Origin');
    const preflight = await raw(live.rpcUrl, 'OPTIONS', { Origin: 'http://127.0.0.1:3000' });
    expect(preflight.status).toBe(204);
    expect(preflight.headers['access-control-allow-origin']).toBe('http://127.0.0.1:3000');
    const sse = await raw(live.eventsUrl, 'GET', { Origin: 'https://app.localhost' });
    expect(sse.status).toBe(200);
    expect(sse.headers['access-control-allow-origin']).toBe('https://app.localhost');
    expect(await upgrade(live.wsUrl, { Origin: 'http://[::1]:3000' })).toBe(101);
  });

  it('accepts a request without Origin and emits no CORS headers', async () => {
    const live = await start();
    const res = await post(live.rpcUrl);
    expect(res.status).toBe(200);
    expect(res.headers['access-control-allow-origin']).toBeUndefined();
    expect(await upgrade(live.wsUrl, {})).toBe(101);
  });

  it('accepts an allowlisted origin from options', async () => {
    const live = await start({ allowedOrigins: ['https://ide.example'] });
    const res = await post(live.rpcUrl, { Origin: 'https://ide.example' });
    expect(res.status).toBe(200);
    expect(res.headers['access-control-allow-origin']).toBe('https://ide.example');
    expect(await upgrade(live.wsUrl, { Origin: 'https://ide.example' })).toBe(101);
  });

  it('allows Sec-Fetch-Site: cross-site for programmatic allowedOrigins', async () => {
    const live = await start({ allowedOrigins: ['https://ide.example'] });
    const allowed = await post(live.rpcUrl, {
      Origin: 'https://ide.example',
      'Sec-Fetch-Site': 'cross-site',
    });
    expect(allowed.status).toBe(200);
    const blocked = await post(live.rpcUrl, {
      Origin: 'https://evil.example',
      'Sec-Fetch-Site': 'cross-site',
    });
    expect(blocked.status).toBe(403);
  });

  it('accepts an allowlisted origin from OUMV_ALLOWED_ORIGINS', async () => {
    process.env.OUMV_ALLOWED_ORIGINS = 'https://env.example, https://other.example';
    try {
      const live = await start();
      expect((await post(live.rpcUrl, { Origin: 'https://other.example' })).status).toBe(200);
    } finally {
      delete process.env.OUMV_ALLOWED_ORIGINS;
    }
  });

  it('refuses a rebinding Host without a token', async () => {
    const live = await start();
    const host = { Host: 'evil.example' };
    expect((await post(live.rpcUrl, host)).status).toBe(403);
    expect((await raw(live.eventsUrl, 'GET', host)).status).toBe(403);
    expect(await upgrade(live.wsUrl, host)).toBe(403);
  });

  it('accepts a rebinding Host when a token is configured (the token is the guard)', async () => {
    const live = await start({ authToken: 'secret-token' });
    const headers = { Host: 'evil.example', 'X-OUMV-Session-Token': 'secret-token' };
    expect((await post(live.rpcUrl, headers)).status).toBe(200);
    expect(await upgrade(live.wsUrl, headers)).toBe(101);
    // Still token-guarded, and a foreign Origin is still refused with the token.
    expect((await post(live.rpcUrl, { Host: 'evil.example' })).status).toBe(401);
    expect((await post(live.rpcUrl, { ...headers, Origin: 'https://evil.example' })).status).toBe(403);
  });
});

describe('Fastify binding cross-site guard', () => {
  it('refuses a foreign origin on POST and OPTIONS and reflects loopback', async () => {
    const fastify = Fastify();
    const adapter = await registerTokensafe(fastify, { workspaceDir: process.cwd() });
    await fastify.listen({ port: 0, host: '127.0.0.1' });
    const port = (fastify.server.address() as AddressInfo).port;
    const rpcUrl = `http://127.0.0.1:${port}/__oumv/rpc`;
    try {
      expect((await post(rpcUrl, { Origin: 'https://evil.example' })).status).toBe(403);
      const preflight = await raw(rpcUrl, 'OPTIONS', { Origin: 'https://evil.example' });
      expect(preflight.status).toBe(403);
      expect(preflight.headers['access-control-allow-origin']).toBeUndefined();
      const ok = await post(rpcUrl, { Origin: 'http://localhost:3000' });
      expect(ok.status).toBe(200);
      expect(ok.headers['access-control-allow-origin']).toBe('http://localhost:3000');
      expect((await post(rpcUrl, { Host: 'evil.example' })).status).toBe(403);
    } finally {
      await adapter.dispose();
      await fastify.close();
    }
  });
});

describe('Next binding cross-site guard', () => {
  it('refuses a foreign origin and a rebinding host on the Route Handlers', async () => {
    const handlers = createNextRouteHandlers({ workspaceDir: process.cwd() });
    const request = (headers: Record<string, string>) =>
      new Request('http://127.0.0.1:3000/api/tokensafe', {
        method: 'POST',
        headers: { 'content-type': 'application/json', ...headers },
        body: HANDSHAKE,
      });
    try {
      expect((await handlers.POST(request({ origin: 'https://evil.example' }))).status).toBe(403);
      expect((await handlers.POST(request({ origin: 'http://localhost:3000' }))).status).toBe(200);
      expect(handlers.GET(new Request('http://evil.example/api/tokensafe')).status).toBe(403);
    } finally {
      await handlers.dispose();
    }
  });
});

describe('Next browser bridge cross-site guard', () => {
  const bridgeUrl = 'http://localhost:3000/api/tokensafe/bridge';
  const register = (headers: Record<string, string>, url = bridgeUrl) =>
    new Request(url, {
      method: 'POST',
      headers: { 'content-type': 'application/json', ...headers },
      body: JSON.stringify({ kind: 'register', url: 'http://localhost:3000/', title: 'tab' }),
    });

  it('refuses a foreign origin on register, the command stream and the client module', async () => {
    const bridge = createNextBridgeHandlers({ broker: new BridgeBroker(), enabled: true });
    const evil = { origin: 'https://evil.example' };
    for (const res of [
      await bridge.POST(register(evil)),
      await bridge.GET(new Request(`${bridgeUrl}?session=bs_x&t=y`, { headers: evil })),
      await bridge.GET(new Request(`${bridgeUrl}?client=1`, { headers: evil })),
      await bridge.POST(register({ origin: 'null' })),
    ]) {
      expect(res.status).toBe(403);
      expect(res.headers.get('access-control-allow-origin')).toBeNull();
    }
  });

  it('refuses a rebinding Host even when the runtime has a token (register is unauthenticated)', async () => {
    const runtime = new OumvRuntime({ workspaceDir: process.cwd(), authToken: 'secret-token' });
    const bridge = createNextBridgeHandlers({ broker: new BridgeBroker(), enabled: true, runtime });
    const res = await bridge.POST(register({}, 'http://evil.example:3000/api/tokensafe/bridge'));
    expect(res.status).toBe(403);
  });

  it('keeps the same-origin loopback bridge working end to end', async () => {
    const bridge = createNextBridgeHandlers({ broker: new BridgeBroker(), enabled: true });
    const sameOrigin = { origin: 'http://localhost:3000' };
    const registered = await bridge.POST(register(sameOrigin));
    expect(registered.status).toBe(200);
    const { sessionId, token } = (await registered.json()) as { sessionId: string; token: string };

    const push = await bridge.POST(
      new Request(`${bridgeUrl}?session=${sessionId}&t=${token}`, {
        method: 'POST',
        headers: { 'content-type': 'application/json', ...sameOrigin },
        body: JSON.stringify({ kind: 'trace', trace: {} }),
      })
    );
    expect(push.status).toBe(204);

    // EventSource and the module script are same-origin GETs (often without Origin).
    const controller = new AbortController();
    const stream = await bridge.GET(
      new Request(`${bridgeUrl}?session=${sessionId}&t=${token}`, { signal: controller.signal })
    );
    expect(stream.status).toBe(200);
    controller.abort();
    await stream.body?.cancel();
    const client = await bridge.GET(new Request(`${bridgeUrl}?client=1`, { headers: sameOrigin }));
    expect(client.status).toBe(200);
  });

  it('accepts an allowlisted LAN origin and host', async () => {
    const bridge = createNextBridgeHandlers({
      broker: new BridgeBroker(),
      enabled: true,
      allowedOrigins: ['http://192.168.1.5:3000'],
      allowedHosts: ['192.168.1.5'],
    });
    const res = await bridge.POST(
      register({ origin: 'http://192.168.1.5:3000' }, 'http://192.168.1.5:3000/api/tokensafe/bridge')
    );
    expect(res.status).toBe(200);
  });
});

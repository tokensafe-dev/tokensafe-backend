import type { Server as HttpServer } from 'node:http';
import type { Duplex } from 'node:stream';
import { WebSocketServer, type WebSocket } from 'ws';
import type { OumvRuntime } from '../runtime.js';
import { oumvDeploymentAllowed } from '../env.js';
import { isAuthorized, isLoopbackRequest, originPolicyFor } from './http.js';
import { bindWsSession } from './ws-core.js';

export interface WsOptions {
  runtime: OumvRuntime;
  authToken?: string;
  requireAuth?: boolean;
  maxBodyBytes?: number;
  allowedOrigins?: string[];
  allowedHosts?: string[];
}

export interface WsAttachment {
  close: () => Promise<void>;
}

/**
 * WebSocket binding (spec §2.4): JSON-RPC text frames on `<base>/__oumv/rpc`; the
 * connection is bound to the sessionId returned by `oumv/handshake`, and closing it
 * disconnects that session.
 */
export function attachWebSocket(server: HttpServer, options: WsOptions): WsAttachment {
  const runtime = options.runtime;
  const token = options.authToken ?? runtime.authToken ?? '';
  // P0-5 defense in depth: a raw upgrade binding must not mount a surface that
  // the adapter-level gate would have refused. An unset tier is production.
  if (!oumvDeploymentAllowed(token)) {
    return { close: async () => {} };
  }
  const maxPayload = Math.max(1024, options.maxBodyBytes ?? runtime.maxBodyBytes);
  const wss = new WebSocketServer({ noServer: true, maxPayload });
  const policy = originPolicyFor(runtime, options, token);

  const onUpgrade = (req: any, socket: Duplex, head: Buffer) => {
    const pathname = String(req.url || '').split('?')[0];
    if (pathname !== runtime.transportPath) return; // another listener may own it
    // WebSocket has no CORS: the Origin/Host/Sec-Fetch-Site check is the only cross-site guard,
    // so it runs before the 101 is ever written.
    const fetchSite = String(req.headers?.['sec-fetch-site'] ?? '').trim().toLowerCase();
    const rawOrigin = String(req.headers?.origin ?? '').trim();
    if (fetchSite === 'cross-site') {
      const explicit = new Set(
        [...(options.allowedOrigins ?? []), ...String(process.env.OUMV_ALLOWED_ORIGINS ?? '').split(',')]
          .map((s) => s.trim().replace(/\/+$/, '').toLowerCase())
          .filter((s) => s && s !== '*')
      );
      if (!rawOrigin || !explicit.has(rawOrigin.replace(/\/+$/, '').toLowerCase())) {
        socket.write('HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n');
        socket.destroy();
        return;
      }
    }
    if (!policy.check(req.headers?.origin, req.headers?.host).ok) {
      socket.write('HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n');
      socket.destroy();
      return;
    }
    if (!isAuthorized(req, token, Boolean(options.requireAuth))) {
      socket.write('HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n');
      socket.destroy();
      return;
    }
    if (!token && !isLoopbackRequest(req)) {
      socket.write('HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n');
      socket.destroy();
      return;
    }
    wss.handleUpgrade(req, socket, head, (ws) => wss.emit('connection', ws, req));
  };
  server.on('upgrade', onUpgrade);

  wss.on('connection', (ws: WebSocket) => {
    // The session/broadcast contract is shared with the Bun/Elysia adapter
    // (`ws-core.ts`), so the two push implementations cannot drift apart.
    const binding = bindWsSession(runtime, (payload) => ws.send(JSON.stringify(payload)));
    ws.on('message', (raw) => {
      void binding.handleMessage(raw);
    });
    ws.on('close', () => binding.handleClose());
  });

  return {
    close: () =>
      new Promise<void>((resolve) => {
        server.off('upgrade', onUpgrade);
        for (const client of wss.clients) client.terminate();
        wss.close(() => resolve());
      }),
  };
}

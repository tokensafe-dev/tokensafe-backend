import type { IncomingMessage, ServerResponse } from 'node:http';
import type { OumvRuntime } from '../runtime.js';
import { guardOrigin, isAuthorized, isLoopbackRequest, originPolicyFor } from './http.js';

export interface SseOptions {
  runtime: OumvRuntime;
  authToken?: string;
  requireAuth?: boolean;
  heartbeatMs?: number;
  pollMs?: number;
  maxConnections?: number;
  allowedOrigins?: string[];
  allowedHosts?: string[];
}

/**
 * SSE binding (spec §2.3): `GET <base>/__oumv/events` streams L4 traces with a
 * monotonic `id`, so `Last-Event-ID` replays what the client missed.
 */
export function createSseHandler(options: SseOptions) {
  const runtime = options.runtime;
  const heartbeatMs = options.heartbeatMs ?? 15_000;
  const pollMs = options.pollMs ?? 300;
  const eventsPath = runtime.transportPath.replace(/\/rpc$/, '/events');
  const token = options.authToken ?? runtime.authToken ?? '';
  const policy = originPolicyFor(runtime, options, token);
  const maxConnections = options.maxConnections ?? (Number(process.env.TOKENSAFE_OUMV_MAX_SSE_CONNECTIONS ?? '') || 64);
  let activeConnections = 0;

  return async function handle(req: IncomingMessage, res: ServerResponse): Promise<boolean> {
    // Express strips the mount prefix from req.url; originalUrl keeps it.
    const pathname = String((req as any).originalUrl ?? req.url ?? '').split('?')[0];
    if (pathname !== eventsPath) return false;
    if (!guardOrigin(policy, req, res)) return true;

    if (req.method !== 'GET') {
      res.statusCode = 405;
      res.end(JSON.stringify({ error: 'SSE requires GET' }));
      return true;
    }
    if (!isAuthorized(req, token, Boolean(options.requireAuth))) {
      res.statusCode = 401;
      res.setHeader('Content-Type', 'application/json');
      res.end(JSON.stringify({ jsonrpc: '2.0', id: null, error: { code: -32007, message: 'PERMISSION_DENIED' } }));
      return true;
    }
    if (!token && !isLoopbackRequest(req)) {
      res.statusCode = 403;
      res.setHeader('Content-Type', 'application/json');
      res.end(
        JSON.stringify({
          jsonrpc: '2.0',
          id: null,
          error: {
            code: -32007,
            message: 'PERMISSION_DENIED: a non-loopback peer requires an OUMV auth token',
            data: { reason: 'token_required_non_loopback' },
          },
        })
      );
      return true;
    }
    if (activeConnections >= maxConnections) {
      res.statusCode = 503;
      res.setHeader('Content-Type', 'application/json');
      res.end(JSON.stringify({ error: 'too many SSE connections' }));
      return true;
    }
    activeConnections += 1;

    res.writeHead(200, {
      'Content-Type': 'text/event-stream',
      'Cache-Control': 'no-cache',
      Connection: 'keep-alive',
      'X-Accel-Buffering': 'no',
    });
    res.write(': connected\n\n');

    let cursor = Number.parseInt(String(req.headers['last-event-id'] ?? '0'), 10);
    if (!Number.isFinite(cursor) || cursor < 0) cursor = 0;

    // §2.3: the per-client buffer is bounded. A slow consumer is disconnected
    // instead of buffered without bound; it replays from Last-Event-ID on reconnect.
    const maxBufferBytes =
      Number(process.env.TOKENSAFE_OUMV_SSE_MAX_BUFFER ?? '') || 1 << 20;

    const flush = () => {
      if (res.destroyed) return;
      if (res.writableLength > maxBufferBytes) {
        res.destroy();
        return;
      }
      // `id` is the event's monotonic sequence, shared by trace and state events,
      // so `Last-Event-ID` replays exactly what the client missed (spec §2.3).
      const events = runtime.eventsSince(cursor);
      for (const event of events) {
        res.write(`id: ${event.id}\nevent: ${event.type}\ndata: ${JSON.stringify(event.data)}\n\n`);
        cursor = event.id;
      }
    };
    flush();

    const poll = setInterval(flush, pollMs);
    const heartbeat = setInterval(() => {
      if (res.destroyed) return;
      if (res.writableLength > maxBufferBytes) {
        res.destroy();
        return;
      }
      res.write(`event: heartbeat\ndata: ${JSON.stringify(new Date().toISOString())}\n\n`);
    }, heartbeatMs);
    let stopped = false;
    const stop = () => {
      if (stopped) return;
      stopped = true;
      activeConnections = Math.max(0, activeConnections - 1);
      clearInterval(poll);
      clearInterval(heartbeat);
      res.end();
    };
    req.on('close', stop);
    res.on('close', stop);
    return true;
  };
}

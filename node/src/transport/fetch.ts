import type http from 'node:http';
import { oumvDeploymentAllowed } from '../env.js';
import { ERROR_CODES } from '../errors.js';
import type { OumvRuntime } from '../runtime.js';
import { Dispatcher, dispatchAll, failure, parsePayload, type JsonRpcRequest } from './dispatcher.js';
import { checkFetchRequest, corsHeadersFor, createOriginPolicy, refusalMessage, type OriginVerdict } from './origin.js';
import { tokensEqual } from '../secure-compare.js';
import { isLoopbackAddress } from './http.js';

/**
 * Web `Request`/`Response` binding for runtimes whose host speaks fetch
 * (Next.js Route Handlers, Elysia/Bun, Hono, workerd). The Node `http` binding in
 * `http.ts` stays the lower-level one; both share `Dispatcher` and `parsePayload`,
 * so the wire shapes cannot drift apart.
 */
export interface FetchHandlerOptions {
  runtime: OumvRuntime;
  authToken?: string;
  maxBodyBytes?: number;
  /**
   * Extra allowed origin(s), merged into `allowedOrigins`; `false` never emits CORS
   * headers (same-origin hosts such as Next Route Handlers). The default reflects
   * an accepted origin (loopback or allowlisted) and is never `*`; a `'*'` entry is
   * ignored. Foreign origins are refused with 403 in every mode.
   */
  cors?: string | string[] | false;
  /** Origins accepted besides loopback (also `OUMV_ALLOWED_ORIGINS`). */
  allowedOrigins?: string[];
  /** Host names accepted besides loopback when no token is set (also `OUMV_ALLOWED_HOSTS`). */
  allowedHosts?: string[];
  /**
   * TCP peer address of the request when the host exposes one (Bun passes
   * `server.requestIP(req)`, Next passes the socket peer where available). With
   * no token configured a non-loopback peer is refused, mirroring `http.ts`:
   * Host is spoofable, the socket peer is not. Empty/absent means an in-process
   * caller with no transport peer, which stays allowed (the origin/host guard
   * and the deployment gate still apply).
   */
  remoteAddress?: string | (() => string | undefined);
}

export interface FetchHandlers {
  /** JSON-RPC over POST (spec §2.2); `OPTIONS` answers the CORS preflight. */
  POST: (request: Request, remoteAddress?: string) => Promise<Response>;
  OPTIONS: (request?: Request) => Response;
  /** SSE event stream (spec §2.3) with `Last-Event-ID` replay. */
  GET: (request: Request, remoteAddress?: string) => Response;
  /** The shared origin/host verdict, for bindings that own another endpoint (WS upgrade). */
  checkOrigin: (request: Request) => OriginVerdict;
}

/** Spec §12: a configured token is always required; no token stays open for dev. */
export function isAuthorizedFetchRequest(request: Request, token: string): boolean {
  if (!token) return true;
  const authorization = request.headers.get('authorization') ?? '';
  const provided =
    request.headers.get('x-oumv-auth-token') ??
    request.headers.get('x-oumv-session-token') ??
    (authorization.toLowerCase().startsWith('bearer ') ? authorization.slice(7).trim() : '');
  return Boolean(provided) && tokensEqual(provided as string, token);
}

const JSON_HEADERS = { 'Content-Type': 'application/json' };

export function createFetchHandlers(options: FetchHandlerOptions): FetchHandlers {
  const runtime = options.runtime;
  const dispatcher = new Dispatcher(runtime);
  const token = options.authToken ?? runtime.authToken ?? '';
  // P0-5 defense in depth: a raw fetch binding must not mount a surface that
  // the adapter-level gate would have refused. An unset tier is production.
  if (!oumvDeploymentAllowed(token)) {
    const notFound = () => new Response(null, { status: 404 });
    return {
      POST: async () => notFound(),
      OPTIONS: () => new Response(null, { status: 204 }),
      GET: () => notFound(),
      checkOrigin: () => ({ ok: true }),
    };
  }
  const maxBodyBytes = options.maxBodyBytes ?? runtime.maxBodyBytes;
  const emitCors = options.cors !== false;
  const corsOrigins = typeof options.cors === 'string' ? [options.cors] : Array.isArray(options.cors) ? options.cors : [];
  const policy = createOriginPolicy({
    allowedOrigins: [...corsOrigins, ...(options.allowedOrigins ?? []), ...runtime.allowedOrigins],
    allowedHosts: [...(options.allowedHosts ?? []), ...runtime.allowedHosts],
    token,
  });

  const judge = (request: Request): OriginVerdict => checkFetchRequest(policy, request);

  const configuredPeer = (): string => {
    const configured = options.remoteAddress;
    const value = typeof configured === 'function' ? configured() : configured;
    return String(value ?? '').trim();
  };

  /** Tokenless transports only accept a peer that is provably on loopback. */
  const peerRefused = (request: Request, remoteAddress?: string): boolean => {
    if (token) return false;
    const peer = String(remoteAddress ?? '').trim() || configuredPeer();
    return Boolean(peer) && !isLoopbackAddress(peer);
  };

  const peerForbidden = (): Response =>
    new Response(
      JSON.stringify(
        failure(null, ERROR_CODES.PERMISSION_DENIED, 'PERMISSION_DENIED: a non-loopback peer requires an OUMV auth token')
      ),
      { status: 403, headers: JSON_HEADERS }
    );

  const withCors = (verdict: OriginVerdict, headers: Record<string, string>): Record<string, string> =>
    emitCors ? { ...headers, ...corsHeadersFor(verdict) } : headers;

  const forbidden = (verdict: Extract<OriginVerdict, { ok: false }>): Response =>
    new Response(
      JSON.stringify(
        failure(null, ERROR_CODES.PERMISSION_DENIED, refusalMessage(verdict), { reason: verdict.reason })
      ),
      { status: 403, headers: JSON_HEADERS }
    );

  const OPTIONS = (request?: Request): Response => {
    const verdict: OriginVerdict = request ? judge(request) : { ok: true };
    if (!verdict.ok) return forbidden(verdict);
    return new Response(null, { status: 204, headers: withCors(verdict, {}) });
  };

  const POST = async (request: Request, remoteAddress?: string): Promise<Response> => {
    const verdict = judge(request);
    if (!verdict.ok) return forbidden(verdict);
    if (peerRefused(request, remoteAddress)) return peerForbidden();
    const jsonResponse = (payload: unknown, status = 200): Response =>
      new Response(JSON.stringify(payload), { status, headers: withCors(verdict, JSON_HEADERS) });
    if (!isAuthorizedFetchRequest(request, token)) {
      return jsonResponse(
        failure(null, ERROR_CODES.PERMISSION_DENIED, 'PERMISSION_DENIED: invalid OUMV session token'),
        401
      );
    }
    // §2.2: the body must be JSON; anything else is a transport failure (415).
    const contentType = String(request.headers.get('content-type') ?? '').split(';')[0].trim().toLowerCase();
    if (contentType !== 'application/json') {
      return jsonResponse(
        failure(null, ERROR_CODES.INVALID_REQUEST, 'INVALID_REQUEST: application/json required'),
        415
      );
    }
    const raw = await request.text();
    if (new TextEncoder().encode(raw).length > maxBodyBytes) {
      return jsonResponse(failure(null, ERROR_CODES.INVALID_REQUEST, 'INVALID_REQUEST: body too large'), 413);
    }
    let payload: JsonRpcRequest | JsonRpcRequest[];
    try {
      payload = parsePayload(raw);
    } catch (error: any) {
      // Keep the parsePayload verdict: invalid JSON is -32700, an empty batch
      // and a non-object body are -32600.
      return jsonResponse(failure(null, error?.code ?? ERROR_CODES.PARSE_ERROR, error?.message ?? 'PARSE_ERROR'));
    }
    try {
      return jsonResponse(await dispatchAll(dispatcher, payload));
    } catch (error: any) {
      return jsonResponse(
        failure(null, error?.code ?? ERROR_CODES.INTERNAL_ERROR, error?.message ?? 'INTERNAL_ERROR')
      );
    }
  };

  const GET = (request: Request, remoteAddress?: string): Response => {
    const verdict = judge(request);
    if (!verdict.ok) return forbidden(verdict);
    if (peerRefused(request, remoteAddress)) return peerForbidden();
    if (!isAuthorizedFetchRequest(request, token)) {
      return new Response(
        JSON.stringify(failure(null, ERROR_CODES.PERMISSION_DENIED, 'PERMISSION_DENIED: invalid OUMV session token')),
        { status: 401, headers: withCors(verdict, JSON_HEADERS) }
      );
    }
    const encoder = new TextEncoder();
    const rawCursor = request.headers.get('last-event-id') ?? '0';
    let cursor = Number.parseInt(rawCursor, 10);
    if (!Number.isFinite(cursor) || cursor < 0) cursor = 0;

    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        let closed = false;
        const write = (text: string) => {
          if (closed) return;
          try {
            controller.enqueue(encoder.encode(text));
          } catch {
            closed = true;
          }
        };
        write(': connected\n\n');
        for (const event of runtime.eventsSince(cursor)) {
          write(`id: ${event.id}\nevent: ${event.type}\ndata: ${JSON.stringify(event.data)}\n\n`);
          cursor = event.id;
        }
        const unsubscribe = runtime.subscribeEvents((event) => {
          if (event.id <= cursor) return;
          cursor = event.id;
          write(`id: ${event.id}\nevent: ${event.type}\ndata: ${JSON.stringify(event.data)}\n\n`);
        });
        const heartbeat = setInterval(() => write(': heartbeat\n\n'), 15_000);
        if (typeof heartbeat === 'object' && 'unref' in heartbeat) heartbeat.unref();
        const close = () => {
          if (closed) return;
          closed = true;
          clearInterval(heartbeat);
          unsubscribe();
          try {
            controller.close();
          } catch {
            // already closed by the consumer
          }
        };
        request.signal.addEventListener('abort', close);
      },
    });

    return new Response(stream, {
      status: 200,
      headers: withCors(verdict, {
        'Content-Type': 'text/event-stream',
        'Cache-Control': 'no-cache',
        Connection: 'keep-alive',
        'X-Accel-Buffering': 'no',
      }),
    });
  };

  return { POST, OPTIONS, GET, checkOrigin: judge };
}

/** Bridges a Web handler into the Node listener the runtime dispatches verify through. */
export function webHandlerToNode(fetchHandler: (request: Request) => Promise<Response>): http.RequestListener {
  return (req, res) => {
    void (async () => {
      const chunks: Buffer[] = [];
      for await (const chunk of req) chunks.push(Buffer.from(chunk));
      const headers = new Headers();
      for (const [key, value] of Object.entries(req.headers)) {
        if (typeof value === 'string') headers.set(key, value);
      }
      const request = new Request(`http://${req.headers.host ?? '127.0.0.1'}${req.url ?? '/'}`, {
        method: req.method,
        headers,
        ...(chunks.length > 0 && req.method !== 'GET' && req.method !== 'HEAD'
          ? { body: Buffer.concat(chunks) }
          : {}),
      });
      const response = await fetchHandler(request);
      res.statusCode = response.status;
      response.headers.forEach((value, key) => res.setHeader(key, value));
      res.end(Buffer.from(await response.arrayBuffer()));
    })().catch(() => {
      if (!res.headersSent) res.statusCode = 500;
      res.end();
    });
  };
}

import type { IncomingMessage, ServerResponse } from 'node:http';
import { oumvDeploymentAllowed } from '../env.js';
import { ERROR_CODES } from '../errors.js';
import type { OumvRuntime } from '../runtime.js';
import { Dispatcher, dispatchAll, failure, parsePayload, validateParsed, type JsonRpcRequest } from './dispatcher.js';
import { corsHeadersFor, createOriginPolicy, refusalMessage, type OriginPolicy } from './origin.js';
import { tokensEqual } from '../secure-compare.js';

export interface HttpHandlerOptions {
  runtime: OumvRuntime;
  authToken?: string;
  requireAuth?: boolean;
  maxBodyBytes?: number;
  /** Origins accepted besides loopback (also `OUMV_ALLOWED_ORIGINS`). */
  allowedOrigins?: string[];
  /** Host names accepted besides loopback when no token is set (also `OUMV_ALLOWED_HOSTS`). */
  allowedHosts?: string[];
}

/** Builds the shared origin/host policy for a Node binding from its options and runtime. */
export function originPolicyFor(
  runtime: OumvRuntime,
  options: { allowedOrigins?: string[]; allowedHosts?: string[] },
  token: string
): OriginPolicy {
  return createOriginPolicy({
    allowedOrigins: [...(options.allowedOrigins ?? []), ...runtime.allowedOrigins],
    allowedHosts: [...(options.allowedHosts ?? []), ...runtime.allowedHosts],
    token,
  });
}

/**
 * Applies the origin/host policy to a Node request. A refused request is answered
 * 403 with no CORS headers and `false` is returned; an accepted one gets the
 * reflected CORS headers (only when it carried an Origin).
 */
export function guardOrigin(policy: OriginPolicy, req: IncomingMessage, res: ServerResponse): boolean {
  const fetchSite = String(req.headers['sec-fetch-site'] ?? '').trim().toLowerCase();
  const rawOrigin = String(req.headers.origin ?? '').trim();
  if (fetchSite === 'cross-site' && (!rawOrigin || !policy.check(rawOrigin, req.headers.host).ok)) {
    res.statusCode = 403;
    res.setHeader('Content-Type', 'application/json');
    res.end(
      JSON.stringify(
        failure(null, ERROR_CODES.PERMISSION_DENIED, 'PERMISSION_DENIED: cross-site request refused', {
          reason: 'origin_not_allowed',
        })
      )
    );
    return false;
  }
  const verdict = policy.check(req.headers.origin, req.headers.host);
  if (!verdict.ok) {
    res.statusCode = 403;
    res.setHeader('Content-Type', 'application/json');
    res.end(
      JSON.stringify(
        failure(null, ERROR_CODES.PERMISSION_DENIED, refusalMessage(verdict), { reason: verdict.reason })
      )
    );
    return false;
  }
  if (fetchSite === 'cross-site' && rawOrigin) {
    let normalized = rawOrigin.replace(/\/+$/, '').toLowerCase();
    try {
      normalized = new URL(rawOrigin).origin.toLowerCase();
    } catch {
      // Keep raw fallback so malformed origins are rejected below.
    }
    if (!policy.allowedOrigins.has(normalized)) {
      res.statusCode = 403;
      res.setHeader('Content-Type', 'application/json');
      res.end(
        JSON.stringify(
          failure(null, ERROR_CODES.PERMISSION_DENIED, 'PERMISSION_DENIED: cross-site loopback request refused', {
            reason: 'origin_not_allowed',
          })
        )
      );
      return false;
    }
  }
  for (const [name, value] of Object.entries(corsHeadersFor(verdict))) res.setHeader(name, value);
  return true;
}

const LOOPBACK = new Set(['127.0.0.1', '::1', '::ffff:127.0.0.1', 'localhost']);

/** True for the textual loopback peers the Node/Bun servers report. */
export function isLoopbackAddress(address: string): boolean {
  const value = String(address ?? '').trim().toLowerCase();
  if (!value) return false;
  if (LOOPBACK.has(value)) return true;
  // IPv4-mapped IPv6 and zone-scoped loopback can both appear on a socket.
  return value.startsWith('127.') || value.startsWith('::ffff:127.') || value === '::1%lo0';
}

/** True when the request carries the expected auth token (`X-OUMV-Auth-Token`,
 * the legacy `X-OUMV-Session-Token`, or Bearer). */
export function isAuthorized(req: IncomingMessage, token: string, requireAuth: boolean): boolean {
  const headerToken = (value: string | string[] | undefined): string =>
    typeof value === 'string' ? value.trim() : Array.isArray(value) ? String(value[0] ?? '').trim() : '';
  const authHeader = typeof req.headers.authorization === 'string' ? req.headers.authorization.trim() : '';
  const bearerToken = authHeader.toLowerCase().startsWith('bearer ') ? authHeader.slice(7).trim() : '';
  const provided =
    headerToken(req.headers['x-oumv-auth-token']) ||
    headerToken(req.headers['x-oumv-session-token']) ||
    bearerToken;
  // A configured token is always required (spec §12): accepting an empty
  // credential because `requireAuth` was not passed is the classic fail-open.
  if (token) return Boolean(provided) && tokensEqual(provided, token);
  return !requireAuth;
}

/**
 * HTTP binding (spec §2.2): POST /__oumv/rpc, single object or batch, 200 for every
 * well-formed request including JSON-RPC errors; 4xx only for transport failures.
 */
export function createHttpHandler(options: HttpHandlerOptions) {
  const runtime = options.runtime;
  const dispatcher = new Dispatcher(runtime);
  const token = options.authToken ?? runtime.authToken ?? '';
  // P0-5 defense in depth: a raw binding must not mount a surface that the
  // adapter-level gate would have refused. An unset tier is production.
  if (!oumvDeploymentAllowed(token)) {
    return async function notFound(
      req: IncomingMessage,
      res: ServerResponse
    ): Promise<boolean> {
      const pathname = String((req as any).originalUrl ?? req.url ?? '').split('?')[0];
      if (pathname !== runtime.transportPath) return false;
      res.statusCode = 404;
      res.end();
      return true;
    };
  }
  const maxBodyBytes = options.maxBodyBytes ?? runtime.maxBodyBytes;
  const policy = originPolicyFor(runtime, options, token);

  return async function handle(req: IncomingMessage, res: ServerResponse): Promise<boolean> {
    // Express strips the mount prefix from req.url; originalUrl keeps it.
    const pathname = String((req as any).originalUrl ?? req.url ?? '').split('?')[0];
    if (pathname !== runtime.transportPath) return false;

    // Cross-site guard first: a foreign Origin (or a rebinding Host) never reaches
    // the preflight, the auth check or the dispatcher.
    if (!guardOrigin(policy, req, res)) return true;

    if (req.method === 'OPTIONS') {
      res.statusCode = 204;
      res.end();
      return true;
    }
    if (req.method !== 'POST') {
      res.statusCode = 405;
      res.setHeader('Content-Type', 'application/json');
      res.end(JSON.stringify({ error: 'Method not allowed' }));
      return true;
    }
    if (!isAuthorized(req, token, Boolean(options.requireAuth))) {
      res.statusCode = 401;
      res.setHeader('Content-Type', 'application/json');
      res.end(JSON.stringify(failure(null, ERROR_CODES.PERMISSION_DENIED, 'PERMISSION_DENIED: invalid OUMV session token')));
      return true;
    }
    // A token authenticates a remote peer; without one the TCP peer itself must be
    // loopback. Host is spoofable behind a reverse proxy, the socket address is not.
    if (!token && !isLoopbackRequest(req)) {
      res.statusCode = 403;
      res.setHeader('Content-Type', 'application/json');
      res.end(
        JSON.stringify(
          failure(null, ERROR_CODES.PERMISSION_DENIED, 'PERMISSION_DENIED: a non-loopback peer requires an OUMV auth token', {
            reason: 'token_required_non_loopback',
          })
        )
      );
      return true;
    }

    // §2.2: the body must be JSON; anything else is a transport failure (415).
    const contentType = String(req.headers['content-type'] ?? '').split(';')[0].trim().toLowerCase();
    if (contentType !== 'application/json') {
      res.statusCode = 415;
      res.setHeader('Content-Type', 'application/json');
      res.end(JSON.stringify(failure(null, ERROR_CODES.INVALID_REQUEST, 'INVALID_REQUEST: application/json required')));
      return true;
    }

    // Express/Fastify body parsers drain the stream before middleware sees it:
    // honour an already-parsed body, otherwise read ours (limit enforced there).
    // Fastify's raw parser hands us the buffered bytes verbatim.
    const preParsed = (req as any).body;
    const rawBody = Buffer.isBuffer(preParsed) ? preParsed : undefined;
    const replyTooLarge = (): true => {
      res.statusCode = 413;
      res.setHeader('Content-Type', 'application/json');
      res.on('finish', () => req.destroy());
      res.end(JSON.stringify(failure(null, ERROR_CODES.INVALID_REQUEST, 'INVALID_REQUEST: body too large')));
      return true;
    };
    const rawContentLength = req.headers['content-length'];
    const declaredLength =
      rawContentLength !== undefined && String(rawContentLength).trim() !== '' ? Number(rawContentLength) : NaN;
    const hasDeclaredLength = Number.isFinite(declaredLength) && declaredLength >= 0;
    if (hasDeclaredLength && declaredLength > maxBodyBytes) {
      return replyTooLarge();
    }
    if (rawBody !== undefined && rawBody.length > maxBodyBytes) {
      return replyTooLarge();
    }
    if (preParsed !== undefined && typeof preParsed === 'object' && !rawBody) {
      // Always measure pre-parsed bodies: compressed Content-Encoding payloads can
      // carry a small Content-Length while expanding past maxBodyBytes (§2.2).
      if (Buffer.byteLength(JSON.stringify(preParsed), 'utf-8') > maxBodyBytes) {
        return replyTooLarge();
      }
    }
    const chunks: Buffer[] = [];
    let size = 0;
    if (preParsed === undefined) {
      for await (const chunk of req) {
        const buffer = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
        size += buffer.length;
        if (size > maxBodyBytes) {
          return replyTooLarge();
        }
        chunks.push(buffer);
      }
    }

    res.setHeader('Content-Type', 'application/json');
    try {
      const payload =
        rawBody !== undefined
          ? parsePayload(rawBody.toString('utf-8'))
          : preParsed !== undefined && typeof preParsed === 'object'
            ? (validateParsed(preParsed as JsonRpcRequest | JsonRpcRequest[]), preParsed as JsonRpcRequest | JsonRpcRequest[])
            : parsePayload(Buffer.concat(chunks).toString('utf-8'));
      const response = await dispatchAll(dispatcher, payload);
      res.statusCode = 200;
      res.end(JSON.stringify(response));
    } catch (error: any) {
      res.statusCode = 200;
      res.end(
        JSON.stringify(
          failure(null, error?.code ?? ERROR_CODES.INTERNAL_ERROR, error?.message ?? 'INTERNAL_ERROR: unreadable body')
        )
      );
    }
    return true;
  };
}

export function isLoopbackRequest(req: IncomingMessage): boolean {
  return isLoopbackAddress(String(req.socket?.remoteAddress ?? ''));
}

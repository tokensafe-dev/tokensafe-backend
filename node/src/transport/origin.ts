/**
 * Cross-site guard shared by every OUMV binding (HTTP RPC + preflight, SSE,
 * WebSocket upgrade, fetch/Bun, Express, Fastify, Next, Elysia).
 *
 * OUMV exposes source read and write, and by default no token is configured, so
 * a page the developer happens to visit must not be able to drive it:
 *
 * 1. `Origin`: when present it must be loopback (`localhost`, `*.localhost`,
 *    `127.0.0.0/8`, `[::1]`; http or https, any port) or exactly match an
 *    allowlist entry. The opaque `null` origin is always refused. Requests
 *    without `Origin` (agents, curl, the gateway) are not affected.
 * 2. `Host` (DNS rebinding): without a configured token the Host hostname must be
 *    loopback or allowlisted. With a token the check is skipped: a rebinding page
 *    cannot know the token.
 * 3. CORS is never `*`: an accepted origin is reflected with `Vary: Origin`; a
 *    refused one gets 403 and no CORS headers.
 *
 * Allowlists come from adapter options and from `OUMV_ALLOWED_ORIGINS` /
 * `OUMV_ALLOWED_HOSTS` (comma-separated).
 */

export interface OriginPolicyOptions {
  /** Origins accepted in addition to loopback, matched exactly (e.g. `https://app.example.dev:8443`). */
  allowedOrigins?: readonly (string | undefined | null)[];
  /** Host names (or `host:port`) accepted in addition to loopback for the DNS-rebinding check. */
  allowedHosts?: readonly (string | undefined | null)[];
  /** Configured transport token; when non-empty the Host check is skipped. */
  token?: string;
  /** Environment to read `OUMV_ALLOWED_ORIGINS` / `OUMV_ALLOWED_HOSTS` from (default: process.env). */
  env?: Record<string, string | undefined>;
}

export type OriginVerdict =
  | { ok: true; /** The origin to reflect, absent when the request carried none. */ origin?: string }
  | { ok: false; reason: 'origin_not_allowed' | 'host_not_allowed' };

export interface OriginPolicy {
  readonly allowedOrigins: ReadonlySet<string>;
  readonly allowedHosts: ReadonlySet<string>;
  /** Judges one request from its raw `Origin` and `Host` header values. */
  check(origin: string | string[] | null | undefined, host: string | string[] | null | undefined): OriginVerdict;
}

export const CORS_ALLOW_HEADERS = 'Content-Type, Authorization, X-OUMV-Auth-Token, X-OUMV-Session-Token, Last-Event-ID';
export const CORS_ALLOW_METHODS = 'GET, POST, OPTIONS';

/** Splits a comma-separated env value into trimmed, non-empty entries. */
export function parseList(value: string | undefined | null): string[] {
  if (!value) return [];
  return value
    .split(',')
    .map((entry) => entry.trim())
    .filter(Boolean);
}

/** `localhost`, `*.localhost`, `127.0.0.0/8`, `::1` (brackets optional). */
export function isLoopbackHostname(hostname: string): boolean {
  let name = hostname.trim().toLowerCase();
  if (name.startsWith('[') && name.endsWith(']')) name = name.slice(1, -1);
  if (name.endsWith('.')) name = name.slice(0, -1);
  if (name === 'localhost' || name.endsWith('.localhost')) return true;
  if (name === '::1' || name === '0:0:0:0:0:0:0:1') return true;
  const octets = name.split('.');
  if (octets.length !== 4) return false;
  if (!octets.every((octet) => /^\d{1,3}$/.test(octet) && Number(octet) <= 255)) return false;
  return octets[0] === '127';
}

function first(value: string | string[] | null | undefined): string | undefined {
  const raw = Array.isArray(value) ? value[0] : value;
  if (raw === undefined || raw === null) return undefined;
  return String(raw).trim();
}

function normalizeOrigin(entry: string): string {
  return entry.trim().replace(/\/+$/, '').toLowerCase();
}

/** Hostname of a `Host` header value (`example.com:3000`, `[::1]:3000`). */
export function hostnameOf(host: string): string {
  const value = host.trim().toLowerCase();
  if (value.startsWith('[')) {
    const end = value.indexOf(']');
    return end === -1 ? value : value.slice(0, end + 1);
  }
  const colon = value.indexOf(':');
  // A bare IPv6 literal without brackets is not a valid Host; keep it whole.
  if (colon !== -1 && value.indexOf(':', colon + 1) === -1) return value.slice(0, colon);
  return value;
}

function originAccepted(origin: string, allowed: ReadonlySet<string>): boolean {
  if (origin === 'null' || origin === '') return false;
  if (allowed.has(normalizeOrigin(origin))) return true;
  let url: URL;
  try {
    url = new URL(origin);
  } catch {
    return false;
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') return false;
  return isLoopbackHostname(url.hostname);
}

function hostAccepted(host: string, allowed: ReadonlySet<string>): boolean {
  const value = host.trim().toLowerCase();
  const hostname = hostnameOf(value);
  if (isLoopbackHostname(hostname)) return true;
  return allowed.has(value) || allowed.has(hostname);
}

export function createOriginPolicy(options: OriginPolicyOptions = {}): OriginPolicy {
  const env = options.env ?? process.env;
  const allowedOrigins = new Set<string>();
  for (const entry of [...(options.allowedOrigins ?? []), ...parseList(env.OUMV_ALLOWED_ORIGINS)]) {
    if (typeof entry !== 'string') continue;
    const normalized = normalizeOrigin(entry);
    // A wildcard or the opaque origin is never an allowlist entry.
    if (normalized && normalized !== '*' && normalized !== 'null') allowedOrigins.add(normalized);
  }
  const allowedHosts = new Set<string>();
  for (const entry of [...(options.allowedHosts ?? []), ...parseList(env.OUMV_ALLOWED_HOSTS)]) {
    if (typeof entry !== 'string') continue;
    const normalized = entry.trim().toLowerCase();
    if (normalized && normalized !== '*') allowedHosts.add(normalized);
  }
  const tokenConfigured = Boolean(options.token);

  return {
    allowedOrigins,
    allowedHosts,
    check(rawOrigin, rawHost) {
      const origin = first(rawOrigin);
      if (origin !== undefined && !originAccepted(origin, allowedOrigins)) {
        return { ok: false, reason: 'origin_not_allowed' };
      }
      if (!tokenConfigured) {
        const host = first(rawHost);
        // HTTP/1.1 requires Host. A request without one cannot come from a
        // browser (the browser always sets it), so treating it as "no check"
        // left an easy way to skip the rebinding guard.
        if (host === undefined || host === '' || !hostAccepted(host, allowedHosts)) {
          return { ok: false, reason: 'host_not_allowed' };
        }
      }
      return origin === undefined ? { ok: true } : { ok: true, origin };
    },
  };
}

/**
 * Judges a Web `Request` (fetch/Bun/Next bindings): `Host` header, falling back to
 * the request URL's host when the runtime does not surface the header.
 */
export function checkFetchRequest(policy: OriginPolicy, request: Request): OriginVerdict {
  let host = request.headers.get('host');
  if (host === null) {
    try {
      host = new URL(request.url).host;
    } catch {
      host = null;
    }
  }
  return policy.check(request.headers.get('origin'), host);
}

/** CORS headers for an accepted verdict: reflected origin + `Vary`, never `*`. */
export function corsHeadersFor(verdict: OriginVerdict): Record<string, string> {
  if (!verdict.ok || !verdict.origin) return {};
  return {
    'Access-Control-Allow-Origin': verdict.origin,
    Vary: 'Origin',
    'Access-Control-Allow-Headers': CORS_ALLOW_HEADERS,
    'Access-Control-Allow-Methods': CORS_ALLOW_METHODS,
  };
}

/** Message used in the 403 body (and logs) for a refused request. */
export function refusalMessage(verdict: OriginVerdict): string {
  if (verdict.ok) return '';
  return verdict.reason === 'origin_not_allowed'
    ? 'PERMISSION_DENIED: request Origin is not allowed (loopback or OUMV_ALLOWED_ORIGINS)'
    : 'PERMISSION_DENIED: request Host is not allowed (loopback or OUMV_ALLOWED_HOSTS, or configure an auth token)';
}

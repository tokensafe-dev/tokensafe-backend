import crypto from 'node:crypto';

/** Per-session request budget (spec §3.2, wire 1.8.0). */
export const DEFAULT_RATE_LIMIT = 600;
export const DEFAULT_RATE_WINDOW_SECONDS = 60;
export const MAX_RATE_LIMIT_REQUESTS = 10000;

interface SessionState {
  expiresAt: number;
  /** Wire 1.11.0: sha256 of the auth token the handshake presented. */
  binding?: string;
  /** 0 means unlimited (a registry that does not enforce a budget). */
  limit: number;
  windowStart: number;
  used: number;
}

/** SHA-256 of the configured auth token; the empty token maps to ''. */
export function credentialFingerprint(token: string | null | undefined): string {
  const value = String(token ?? '');
  if (!value) return '';
  return crypto.createHash('sha256').update(value, 'utf-8').digest('hex');
}

/** A live handshake session (spec §3). Absent ids mean stateless callers. */
export class SessionRegistry {
  private readonly sessions = new Map<string, SessionState>();
  readonly ttlSeconds: number;

  constructor(ttlSeconds = 3600) {
    this.ttlSeconds = Math.max(Math.floor(ttlSeconds), 1);
  }

  create(): string {
    return this.createGranted(this.ttlSeconds, 0).id;
  }

  /**
   * Issues a session with a client-requested lifetime (wire 1.5.0), clamped to
   * [1, 86400] seconds, and reports the granted value.
   */
  createWithTtl(ttlSeconds: number): { id: string; ttlSeconds: number } {
    const granted = Math.min(Math.max(Math.floor(ttlSeconds), 1), 86400);
    const id = `sess-${crypto.randomBytes(8).toString('hex')}`;
    this.sessions.set(id, {
      expiresAt: Date.now() + granted * 1000,
      limit: DEFAULT_RATE_LIMIT,
      windowStart: Date.now(),
      used: 0,
    });
    return { id, ttlSeconds: granted };
  }

  /**
   * Issues a session with a lifetime and a request budget (wire 1.8.0). A requested
   * budget only ever tightens the default; asking for nothing grants the default.
   */
  createGranted(
    ttlSeconds: number,
    requestedLimit = 0,
    binding = ''
  ): { id: string; ttlSeconds: number; limit: number; windowSeconds: number } {
    const granted = Math.min(Math.max(Math.floor(ttlSeconds), 1), 86400);
    const requested =
      Number.isFinite(requestedLimit) && requestedLimit > 0
        ? Math.min(Math.max(Math.floor(requestedLimit), 1), MAX_RATE_LIMIT_REQUESTS)
        : DEFAULT_RATE_LIMIT;
    const limit = Math.min(requested, DEFAULT_RATE_LIMIT);
    const id = `sess-${crypto.randomBytes(8).toString('hex')}`;
    this.sessions.set(id, {
      expiresAt: Date.now() + granted * 1000,
      binding,
      limit,
      windowStart: Date.now(),
      used: 0,
    });
    return { id, ttlSeconds: granted, limit, windowSeconds: DEFAULT_RATE_WINDOW_SECONDS };
  }

  /**
   * Charges one request to the session's budget (§3.2). Returns the retry hint in
   * milliseconds when the window is exhausted, `null` when the call may proceed.
   * Unknown or absent ids have no budget to track.
   */
  consume(id?: string | null, binding = ''): number | null {
    if (!id) return null;
    const state = this.sessions.get(id);
    if (!state || state.limit <= 0) return null;
    if ((state.binding ?? '') !== binding) return null;
    const now = Date.now();
    if (now > state.expiresAt) return null;
    if (now - state.windowStart >= DEFAULT_RATE_WINDOW_SECONDS * 1000) {
      state.windowStart = now;
      state.used = 0;
    }
    if (state.used >= state.limit) {
      return Math.max(state.windowStart + DEFAULT_RATE_WINDOW_SECONDS * 1000 - now, 1);
    }
    state.used += 1;
    return null;
  }

  /** Unknown or expired ids are invalid; expiry is enforced on read. */
  validate(id?: string | null, binding = ''): boolean {
    if (!id) return true;
    const state = this.sessions.get(id);
    if (state === undefined) return false;
    // Wire 1.11.0: a session replayed with a different credential is dead.
    if ((state.binding ?? '') !== binding) {
      this.sessions.delete(id);
      return false;
    }
    if (Date.now() > state.expiresAt) {
      this.sessions.delete(id);
      return false;
    }
    return true;
  }

  delete(id?: string | null): boolean {
    if (!id) return false;
    return this.sessions.delete(id);
  }

  count(): number {
    return this.sessions.size;
  }
}

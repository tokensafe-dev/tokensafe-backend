import { ERROR_CODES, OumvError } from './errors.js';

/**
 * §3 (wire 1.6.0) cooperative cancellation.
 *
 * A runtime that advertises `sessions.cancel` tracks the requests it is currently
 * executing. `oumv/cancel` flips a flag (and aborts the child process a build is
 * waiting on); the cancelled request then answers -32008 `reason="cancelled"`.
 * An unknown requestId stays a result, never an error (§3, cancellation is
 * best-effort by design).
 */

/** One request that is observably in flight. */
export interface InFlightRequest {
  readonly requestId: string;
  readonly sessionId: string;
  cancelled: boolean;
  done: boolean;
  readonly abort: AbortController;
}

interface FinishedRequest {
  finishedAt: number;
}

/** How long a finished request stays known, so a late cancel says `finished`. */
const FINISHED_TTL_MS = 60_000;

function key(sessionId: string, requestId: string): string {
  return `${sessionId}\u0000${requestId}`;
}

export class CancellationRegistry {
  private readonly active = new Map<string, InFlightRequest>();
  private readonly lastActive = new Map<string, string>();
  private readonly finished = new Map<string, FinishedRequest>();

  /** Starts tracking a request; the dispatcher calls this before dispatch. */
  begin(sessionId: string, requestId: string): InFlightRequest {
    this.prune();
    const entry: InFlightRequest = {
      requestId,
      sessionId,
      cancelled: false,
      done: false,
      abort: new AbortController(),
    };
    this.active.set(key(sessionId, requestId), entry);
    this.lastActive.set(sessionId, requestId);
    return entry;
  }

  /** Marks a request finished; a later cancel reports `finished:true`. */
  end(entry: InFlightRequest): void {
    entry.done = true;
    const k = key(entry.sessionId, entry.requestId);
    if (this.active.get(k) === entry) {
      this.active.delete(k);
      this.finished.set(k, { finishedAt: Date.now() });
    }
    if (this.lastActive.get(entry.sessionId) === entry.requestId) {
      this.lastActive.delete(entry.sessionId);
    }
  }

  /** The live entry for an in-flight request, if any. */
  find(sessionId: string, requestId: string): InFlightRequest | undefined {
    return this.active.get(key(sessionId, requestId));
  }

  /**
   * §3 result shape: an in-flight id is cancelled, a finished id answers
   * `finished:true`, an unknown id is `cancelled:false` (never an error).
   * `target:"last"` cancels the session's most recent in-flight request.
   */
  cancel(
    sessionId: string,
    requestId: string,
    targetLast: boolean
  ): { cancelled: boolean; requestId?: string; finished?: boolean } {
    this.prune();
    let effective = requestId;
    if (!effective && targetLast) effective = this.lastActive.get(sessionId) ?? '';
    if (!effective) {
      if (targetLast) return { cancelled: false, finished: true };
      return { cancelled: false };
    }
    const entry = this.active.get(key(sessionId, effective));
    if (entry) {
      entry.cancelled = true;
      entry.abort.abort();
      return { cancelled: true, requestId: effective };
    }
    if (this.finished.has(key(sessionId, effective))) {
      return { cancelled: false, requestId: effective, finished: true };
    }
    return { cancelled: false, requestId: effective };
  }

  /** Drops finished entries past their TTL so the map stays bounded. */
  private prune(): void {
    const cutoff = Date.now() - FINISHED_TTL_MS;
    for (const [k, value] of this.finished) {
      if (value.finishedAt < cutoff) this.finished.delete(k);
    }
  }
}

/** The -32008 a cancelled request answers with (§3). */
export function requestCancelled(): OumvError {
  return new OumvError(ERROR_CODES.RUNTIME_UNAVAILABLE, 'RUNTIME_UNAVAILABLE: request cancelled', {
    reason: 'cancelled',
  });
}

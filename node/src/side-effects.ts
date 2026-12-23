import { AsyncLocalStorage } from 'node:async_hooks';

export type SideEffectMode = 'fail_closed' | 'record_stub' | 'allow';

export interface SideEffectPolicy {
  mode?: SideEffectMode;
  allowHosts?: string[];
}

export interface SideEffectRecord {
  kind: 'http' | 'broker' | 'email' | 'file' | 'external';
  target: string;
  method?: string;
  topic?: string;
  action: 'blocked' | 'stubbed' | 'allowed';
  summary?: string;
}

export interface SideEffectStore {
  mode: SideEffectMode;
  allowHosts: string[];
  sandboxSession?: string;
  traceparent?: string;
  captured: SideEffectRecord[];
  blocked: boolean;
}

export class SideEffectBlockedError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'SideEffectBlockedError';
  }
}

const storage = new AsyncLocalStorage<SideEffectStore>();
let patchCount = 0;
let originalFetch: typeof globalThis.fetch | null = null;

function isHostAllowed(urlStr: string, allowHosts: string[]): boolean {
  try {
    const u = new URL(urlStr);
    const host = u.hostname.toLowerCase();
    const hostPort = u.host.toLowerCase();
    if (host === '127.0.0.1' || host === 'localhost' || host === '::1') return true;
    return allowHosts.some((raw) => {
      const al = raw.trim().toLowerCase();
      return al !== '' && (host === al || hostPort === al);
    });
  } catch {
    return false;
  }
}

function safeTarget(urlStr: string): string {
  try {
    const u = new URL(urlStr);
    return `${u.host}${u.pathname}`;
  } catch {
    return urlStr;
  }
}

function installFetchPatch(): void {
  patchCount += 1;
  if (patchCount > 1 || typeof globalThis.fetch !== 'function') return;
  originalFetch = globalThis.fetch;
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const store = storage.getStore();
    if (!store) return originalFetch!(input, init);
    const urlStr = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
    const method = (init?.method ?? (typeof input === 'object' && 'method' in input ? input.method : 'GET') ?? 'GET').toUpperCase();
    const target = safeTarget(urlStr);
    if (isHostAllowed(urlStr, store.allowHosts)) {
      const headers = new Headers(init?.headers ?? (typeof input === 'object' && 'headers' in input ? input.headers : undefined));
      if (store.sandboxSession) headers.set('X-OUMV-Sandbox-Session', store.sandboxSession);
      if (store.traceparent) headers.set('traceparent', store.traceparent);
      store.captured.push({ kind: 'http', target, method, action: 'allowed' });
      return originalFetch!(input, { ...init, headers });
    }
    if (store.mode === 'allow') {
      store.captured.push({ kind: 'http', target, method, action: 'allowed' });
      return originalFetch!(input, init);
    }
    if (store.mode === 'record_stub') {
      store.captured.push({ kind: 'http', target, method, action: 'stubbed', summary: 'outbound HTTP stubbed by sandbox' });
      return new Response('{"oumv_stub":true}', {
        status: 200,
        headers: { 'content-type': 'application/json', 'x-oumv-stub': '1' },
      });
    }
    store.blocked = true;
    store.captured.push({ kind: 'http', target, method, action: 'blocked', summary: 'outbound HTTP blocked by fail_closed sandbox' });
    throw new SideEffectBlockedError(`OUMV_SIDE_EFFECT_BLOCKED: ${method} ${target}`);
  }) as typeof globalThis.fetch;
}

function uninstallFetchPatch(): void {
  if (patchCount <= 0) return;
  patchCount -= 1;
  if (patchCount === 0 && originalFetch) {
    globalThis.fetch = originalFetch;
    originalFetch = null;
  }
}

export async function runWithSideEffectGuard<T>(
  opts: { policy?: SideEffectPolicy; sandboxSession?: string; traceparent?: string },
  fn: () => Promise<T>
): Promise<{ result?: T; error?: unknown; captured: SideEffectRecord[]; blocked: boolean }> {
  const rawMode = opts.policy?.mode;
  const mode: SideEffectMode = rawMode === 'record_stub' || rawMode === 'allow' ? rawMode : 'fail_closed';
  const store: SideEffectStore = {
    mode,
    allowHosts: Array.isArray(opts.policy?.allowHosts) ? opts.policy!.allowHosts : [],
    sandboxSession: opts.sandboxSession,
    traceparent: opts.traceparent,
    captured: [],
    blocked: false,
  };
  installFetchPatch();
  try {
    const result = await storage.run(store, fn);
    return { result, captured: store.captured, blocked: store.blocked };
  } catch (error) {
    return { error, captured: store.captured, blocked: store.blocked };
  } finally {
    uninstallFetchPatch();
  }
}

export function guardBrokerPublish(broker: string, topic: string): void {
  const store = storage.getStore();
  if (!store) return;
  const target = `${broker}://${topic}`;
  if (store.mode === 'allow') {
    store.captured.push({ kind: 'broker', target, topic, action: 'allowed' });
    return;
  }
  if (store.mode === 'record_stub') {
    store.captured.push({ kind: 'broker', target, topic, action: 'stubbed', summary: 'broker publish suppressed by sandbox' });
    return;
  }
  store.blocked = true;
  store.captured.push({ kind: 'broker', target, topic, action: 'blocked', summary: 'broker publish blocked by fail_closed sandbox' });
  throw new SideEffectBlockedError(`OUMV_SIDE_EFFECT_BLOCKED: broker ${target}`);
}

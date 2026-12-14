import { Elysia } from 'elysia';
import { deleteDescriptor, writeDescriptor } from '../descriptor.js';
import { createReadOnlyRuntime } from '../readonly.js';
import { OumvRuntime, type OumvRuntimeOptions } from '../runtime.js';
import { createFetchHandlers, isAuthorizedFetchRequest, webHandlerToNode } from '../transport/fetch.js';
import { isLoopbackAddress } from '../transport/http.js';
import { bindWsSession, type WsSessionBinding } from '../transport/ws-core.js';
import { oumvDeploymentAllowed } from '../env.js';

/**
 * Elysia / Bun adapter.
 *
 * Elysia handlers are Web `Request`/`Response` functions on top of `Bun.serve`, so
 * the runtime is mounted through the fetch binding (`transport/fetch.ts`) rather
 * than the Node `IncomingMessage` one. The L1 route table comes from the composed
 * app in `onStart` — Elysia has no `onRoute` hook, but `onStart` receives the host
 * app with `routes` populated and `server.port` already bound, which is also when
 * the zero-footprint descriptor is written.
 *
 *   import { oumv } from 'tokensafe-backend-node/elysia';
 *   const app = new Elysia().use(oumv());
 *   app.listen(3000);
 *
 * Read-only deployments use `oumv({ readOnly: true })`: mutating methods are not
 * registered at all (spec §8.5), the same shape as `createReadOnlyRuntime`.
 */
export interface ElysiaAdapterOptions extends OumvRuntimeOptions {
  /** Reuse an existing runtime instead of creating one. */
  runtime?: OumvRuntime;
  /** Public JSON-RPC URL; defaults to `http://127.0.0.1:<port><transportPath>` on start. */
  publicUrl?: string;
  /** Set false to skip the descriptor even when the URL is known. */
  descriptor?: boolean;
  /** §8.5: register a read-only runtime (no applyEdit/previewEdit/verify/build). */
  readOnly?: boolean;
  /** Require an auth token on all requests (fails closed if true without token). */
  requireAuth?: boolean;
  /** Extra host routes when the composed app is not introspectable (tests, custom routers). */
  routes?: Array<{ method: string; path: string; handlerName?: string }>;
}

/**
 * Bun exposes the TCP peer through `server.requestIP(request)`. Elysia's context
 * `server` is the Bun server in a real deployment and absent in bare tests, so
 * the lookup is defensive.
 */
function peerAddressOf(server: any, request: Request): string | undefined {
  try {
    const info = server?.requestIP?.(request);
    if (!info) return undefined;
    const address = typeof info === 'string' ? info : info.address;
    return typeof address === 'string' && address ? address : undefined;
  } catch {
    return undefined;
  }
}

export interface ElysiaAdapter {
  runtime: OumvRuntime;
  plugin: Elysia;
  dispose: () => Promise<void>;
}

const SKIP_METHODS = new Set(['WS', 'HEAD', 'OPTIONS']);

export function createElysiaPlugin(options: ElysiaAdapterOptions = {}): ElysiaAdapter {
  const workspaceDir = options.workspaceDir ?? process.cwd();
  const runtime =
    options.runtime ??
    (options.readOnly
      ? createReadOnlyRuntime({ ...options, workspaceDir })
      : new OumvRuntime({ ...options, workspaceDir }));
  const token = options.authToken ?? runtime.authToken ?? '';
  // P0-5: production without a token registers no route (the app answers 404).
  if (!oumvDeploymentAllowed(token)) {
    return {
      runtime,
      plugin: new Elysia({ name: 'tokensafe-oumv' }),
      dispose: async () => {
        await runtime.dispose();
      },
    };
  }
  const rpcPath = runtime.transportPath;
  const eventsPath = rpcPath.replace(/\/rpc$/, '/events');
  const handlers = createFetchHandlers({
    runtime,
    authToken: options.authToken,
    maxBodyBytes: options.maxBodyBytes,
    allowedOrigins: options.allowedOrigins,
    allowedHosts: options.allowedHosts,
  });

  // One binding per socket: the session/broadcast contract is shared with the Node
  // `ws` adapter, so the push fixtures certify the same wire on both runtimes.
  const bindings = new WeakMap<object, WsSessionBinding>();
  const bindingFor = (ws: { send: (data: string) => void }): WsSessionBinding => {
    let binding = bindings.get(ws);
    if (!binding) {
      binding = bindWsSession(runtime, (payload) => ws.send(JSON.stringify(payload)));
      bindings.set(ws, binding);
    }
    return binding;
  };

  const plugin = new Elysia({ name: 'tokensafe-oumv' })
    .options(rpcPath, ({ request }) => handlers.OPTIONS(request))
    .post(rpcPath, ({ request, server }) => handlers.POST(request, peerAddressOf(server, request)))
    .get(eventsPath, ({ request, server }) => handlers.GET(request, peerAddressOf(server, request)))
    .ws(rpcPath, {
      beforeHandle({ request, server, set }) {
        // WebSocket has no CORS: refuse a foreign Origin / rebinding Host before the upgrade.
        const verdict = handlers.checkOrigin(request);
        if (!verdict.ok) {
          set.status = 403;
          return {
            jsonrpc: '2.0',
            id: null,
            error: {
              code: -32007,
              message: 'PERMISSION_DENIED: request Origin or Host is not allowed',
              data: { reason: verdict.reason },
            },
          };
        }
        // Fail closed if requireAuth is requested without a token, or enforce configured token.
        if (options.requireAuth && !token) {
          set.status = 401;
          return { error: 'PERMISSION_DENIED: OUMV session token required' };
        }
        if (token && !isAuthorizedFetchRequest(request, token)) {
          set.status = 401;
          return { error: 'PERMISSION_DENIED: invalid OUMV session token' };
        }
        // Tokenless mode must only accept loopback peers.
        if (!token) {
          const peer = peerAddressOf(server, request);
          if (peer && !isLoopbackAddress(peer)) {
            set.status = 403;
            return { error: 'PERMISSION_DENIED: a non-loopback peer requires an OUMV auth token' };
          }
        }
      },
      message(ws, message) {
        void bindingFor(ws as { send: (data: string) => void }).handleMessage(message);
      },
      close(ws) {
        bindings.get(ws as object)?.handleClose();
      },
    })
    .onStart((app: any) => {
      const routes = [...(options.routes ?? [])];
      for (const route of app?.routes ?? []) {
        const method = String(route?.method ?? '').toUpperCase();
        const path = String(route?.path ?? '');
        if (!method || SKIP_METHODS.has(method) || !path) continue;
        if (path === rpcPath || path === eventsPath) continue;
        routes.push({ method, path, handlerName: (route?.handler as any)?.name });
      }
      for (const route of routes) {
        runtime.registerRoute(route.method, route.path, route.handlerName || 'handler');
      }
      // `verify` dispatches through the composed app, exactly like the Next adapter;
      // no loopback server is started under Bun.
      runtime.setHandler(webHandlerToNode((request: Request) => app.handle(request)));
      runtime.setTransports(['http', 'sse', 'ws']);

      const port = app?.server?.port;
      const publicUrl = options.publicUrl ?? (port ? `http://127.0.0.1:${port}${rpcPath}` : '');
      if (publicUrl && options.descriptor !== false) {
        writeDescriptor(workspaceDir, {
          type: 'backend',
          name: runtime.name,
          version: runtime.version,
          url: publicUrl,
          ...(token ? { authToken: token } : {}),
          workspace: workspaceDir,
          capabilities: { observeLevels: ['L0', 'L1', 'L2', 'L3', 'L4'], transports: ['http', 'sse', 'ws'] },
          startedAt: new Date().toISOString(),
        });
      }
    })
    .onStop(async () => {
      deleteDescriptor(workspaceDir);
      await runtime.dispose();
    });

  return {
    runtime,
    plugin,
    dispose: async () => {
      deleteDescriptor(workspaceDir);
      await runtime.dispose();
    },
  };
}

/** `app.use(oumv())` shorthand; the full handle is `createElysiaPlugin`. */
export function oumv(options: ElysiaAdapterOptions = {}): Elysia {
  return createElysiaPlugin(options).plugin;
}

import type { IncomingMessage, Server } from 'node:http';
import type { Express } from 'express';
import path from 'node:path';
import { deleteDescriptor, writeDescriptor } from '../descriptor.js';
import { ERROR_CODES } from '../errors.js';
import { OumvRuntime, type OumvRuntimeOptions } from '../runtime.js';
import { failure } from '../transport/dispatcher.js';
import { createHttpHandler } from '../transport/http.js';
import { createSseHandler } from '../transport/sse.js';
import { withDetectedSandbox } from '../sandbox-detect.js';
import { attachWebSocket, type WsAttachment } from '../transport/ws.js';
import { oumvDeploymentAllowed } from '../env.js';

export interface ExpressAdapterOptions extends OumvRuntimeOptions {
  /** Reuse an existing runtime (created before routes when tracing must wrap them). */
  runtime?: OumvRuntime;
  /** Workspace root for path jails and OCC (defaults to cwd). */
  workspaceDir?: string;
  /** Public JSON-RPC URL; when set, the discovery descriptor is written. */
  publicUrl?: string;
  requireAuth?: boolean;
  descriptor?: boolean;
}

export interface ExpressAdapter {
  runtime: OumvRuntime;
  /** Mounts the WebSocket upgrade on the http server that serves this app. */
  attachWebSocket: (server: Server) => WsAttachment;
  dispose: () => Promise<void>;
}

interface ExpressLayer {
  route?: { path: string; methods: Record<string, boolean>; stack?: Array<{ name?: string }> };
  name?: string;
  handle?: { stack?: ExpressLayer[] };
}

/** Best-effort route introspection for Express 4 (`_router`) and 5 (`router`). */
function collectExpressRoutes(app: Express): Array<{ method: string; path: string; handlerName?: string }> {
  const anyApp = app as any;
  // Express 4.22 exposes `app.router` as a throwing deprecation getter; `_router`
  // is the stable internal for 4.x, `router` is the public one in 5.x.
  let stack: ExpressLayer[] = [];
  try {
    stack = anyApp._router?.stack ?? [];
  } catch {}
  if (stack.length === 0) {
    try {
      stack = anyApp.router?.stack ?? [];
    } catch {}
  }
  const routes: Array<{ method: string; path: string; handlerName?: string }> = [];
  for (const layer of stack) {
    if (layer.route) {
      const methods = Object.keys(layer.route.methods ?? {}).filter((m) => layer.route!.methods[m]);
      const handlerName = layer.route.stack?.find((entry) => entry?.name && entry.name !== 'router')?.name;
      for (const method of methods) {
        routes.push({ method: method.toUpperCase(), path: layer.route.path, handlerName });
      }
    }
  }
  return routes;
}

/**
 * Mounts the OUMV runtime on an Express app:
 *
 *   const oumv = mountTokensafe(app, { publicUrl: 'http://127.0.0.1:3000/__oumv/rpc' });
 *   const server = app.listen(3000); oumv.attachWebSocket(server);
 *
 * Must be called before the routes you want in L1, or those routes are registered
 * lazily on the first observe (see `runtime.registerRoute`).
 */
export function mountTokensafe(app: Express, options: ExpressAdapterOptions = {}): ExpressAdapter {
  const runtime =
    options.runtime ??
    new OumvRuntime({
      // Explicit sandbox wiring wins; otherwise adopt the db/prisma the app holds.
      ...withDetectedSandbox(app, options),
      workspaceDir: options.workspaceDir ?? process.cwd(),
      handler: (app as unknown) as ExpressAdapterOptions['handler'],
    });

  // P0-5: a production deployment without a token mounts nothing (the app keeps
  // its own 404); a configured token enables the authenticated surface.
  if (!oumvDeploymentAllowed(options.authToken ?? runtime.authToken ?? '')) {
    return {
      runtime,
      attachWebSocket: () => ({ close: async () => {} }),
      dispose: async () => {
        await runtime.dispose();
      },
    };
  }

  for (const route of collectExpressRoutes(app)) {
    runtime.registerRoute(route.method, route.path, route.handlerName);
  }
  runtime.setHandler(app as any);

  // Cross-site guard allowlists also apply when a pre-built runtime is reused.
  const guardOptions = { allowedOrigins: options.allowedOrigins, allowedHosts: options.allowedHosts };
  const httpHandler = createHttpHandler({ runtime, authToken: options.authToken, requireAuth: options.requireAuth, ...guardOptions });
  const sseHandler = createSseHandler({ runtime, authToken: options.authToken, requireAuth: options.requireAuth, ...guardOptions });

  // Express matches by prefix: guard inside each handler on the exact path.
  // A rejected handler promise used to surface as an unhandled rejection (the
  // `void` discarded it), which Node treats as fatal; answer 500 instead.
  const failed = (res: any, err: unknown): void => {
    if (res.headersSent) {
      res.end?.();
      return;
    }
    res
      .status(500)
      .set('Content-Type', 'application/json')
      .json(failure(null, ERROR_CODES.INTERNAL_ERROR, `INTERNAL_ERROR: ${err instanceof Error ? err.message : String(err)}`));
  };
  app.use(runtime.transportPath, (req, res, next) => {
    void httpHandler(req, res).then((handled) => {
      if (!handled) next();
    }, (err) => failed(res, err));
  });
  const eventsPath = runtime.transportPath.replace(/\/rpc$/, '/events');
  app.use(eventsPath, (req, res, next) => {
    void sseHandler(req, res).then((handled) => {
      if (!handled) next();
    }, (err) => failed(res, err));
  });

  // A host body parser mounted before the adapter rejects malformed JSON with 400.
  // §2.2 wants 200 + -32700 (4xx is reserved for 401/403/405/413) and 413 for an
  // oversized body, so those two parser failures are rewritten on the RPC path.
  app.use((err: any, req: any, res: any, next: any) => {
    const pathname = String(req?.originalUrl ?? req?.url ?? '').split('?')[0];
    if (pathname !== runtime.transportPath) {
      next(err);
      return;
    }
    if (err?.type === 'entity.parse.failed') {
      res
        .status(200)
        .set('Content-Type', 'application/json')
        .json(failure(null, ERROR_CODES.PARSE_ERROR, `Parse error: ${err.message}`));
      return;
    }
    if (err?.type === 'entity.too.large') {
      res
        .status(413)
        .set('Content-Type', 'application/json')
        .json(failure(null, ERROR_CODES.INVALID_REQUEST, 'INVALID_REQUEST: body too large'));
      return;
    }
    next(err);
  });

  runtime.setTransports(['http', 'sse']);

  if (options.publicUrl && options.descriptor !== false) {
    writeDescriptor(runtime.workspaceDir, {
      type: 'backend',
      name: runtime.name,
      version: runtime.version,
      url: options.publicUrl,
      ...(options.authToken ? { sessionToken: options.authToken } : {}),
      workspace: runtime.workspaceDir,
      capabilities: { observeLevels: ['L0', 'L1', 'L2', 'L3', 'L4'], transports: ['http', 'sse'] },
      startedAt: new Date().toISOString(),
    });
  }

  return {
    runtime,
    attachWebSocket: (server: Server) => {
      const attachment = attachWebSocket(server, { runtime, authToken: options.authToken, requireAuth: options.requireAuth, ...guardOptions });
      runtime.setTransports(['http', 'sse', 'ws']);
      return attachment;
    },
    dispose: async () => {
      await runtime.dispose();
      deleteDescriptor(runtime.workspaceDir);
    },
  };
}

/** Records every request as an L4 trace. Mount before your routes. */
export function tracingMiddleware(runtime: OumvRuntime) {
  return function oumvTracing(req: IncomingMessage, res: any, next: () => void) {
    const startedAt = process.hrtime.bigint();
    res.once('finish', () => {
      if (String(req.url || '').startsWith(runtime.transportPath)) return;
      const durationMs = Number(process.hrtime.bigint() - startedAt) / 1_000_000;
      runtime.recordTrace({
        method: String(req.method || 'GET'),
        path: String(req.url || '/').split('?')[0],
        route: String(req.url || '/').split('?')[0],
        handler: 'express',
        statusCode: Number(res.statusCode) || 200,
        durationMs,
      });
    });
    next();
  };
}

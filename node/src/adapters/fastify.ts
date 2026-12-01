import type { FastifyInstance, FastifyReply, FastifyRequest } from 'fastify';
import { deleteDescriptor, writeDescriptor } from '../descriptor.js';
import { OumvRuntime, type OumvRuntimeOptions } from '../runtime.js';
import { createHttpHandler } from '../transport/http.js';
import { createSseHandler } from '../transport/sse.js';
import { withDetectedSandbox } from '../sandbox-detect.js';
import { attachWebSocket, type WsAttachment } from '../transport/ws.js';
import { oumvDeploymentAllowed } from '../env.js';

export interface FastifyAdapterOptions extends OumvRuntimeOptions {
  /** Reuse an existing runtime (one instance per app, mounted before/after routes). */
  runtime?: OumvRuntime;
  publicUrl?: string;
  requireAuth?: boolean;
  descriptor?: boolean;
}

export interface FastifyAdapter {
  runtime: OumvRuntime;
  attachWebSocket: () => WsAttachment;
  dispose: () => Promise<void>;
}

/**
 * Registers the OUMV runtime on a Fastify instance. Routes are captured with the
 * `onRoute` hook (no private APIs), and verification dispatches through Fastify's
 * own request pipeline.
 */
export async function registerTokensafe(
  fastify: FastifyInstance,
  options: FastifyAdapterOptions = {}
): Promise<FastifyAdapter> {
  const runtime =
    options.runtime ??
    new OumvRuntime({
      // Explicit sandbox wiring wins; otherwise adopt a db/prisma decoration.
      ...withDetectedSandbox(fastify, options),
      workspaceDir: options.workspaceDir ?? process.cwd(),
    });

  // P0-5: production without a token mounts nothing.
  if (!oumvDeploymentAllowed(options.authToken ?? runtime.authToken ?? '')) {
    return {
      runtime,
      attachWebSocket: () => ({ close: async () => {} }),
      dispose: async () => {
        await runtime.dispose();
      },
    };
  }

  const eventsPath = runtime.transportPath.replace(/\/rpc$/, '/events');
  fastify.addHook('onRoute', (route) => {
    // Never advertise the adapter's own endpoints as application surface.
    if (route.url === runtime.transportPath || route.url === eventsPath) return;
    const methods = Array.isArray(route.method) ? route.method : [route.method];
    for (const method of methods) {
      if (String(method).toUpperCase() === 'HEAD') continue; // Fastify adds HEAD for GET
      runtime.registerRoute(String(method), route.url, (route.handler as any)?.name);
    }
  });

  runtime.setHandler((req, res) => {
    (fastify as any).routing(req, res);
  });

  // Cross-site guard allowlists also apply when a pre-built runtime is reused.
  const guardOptions = { allowedOrigins: options.allowedOrigins, allowedHosts: options.allowedHosts };
  const httpHandler = createHttpHandler({ runtime, authToken: options.authToken, requireAuth: options.requireAuth, ...guardOptions });
  const sseHandler = createSseHandler({ runtime, authToken: options.authToken, requireAuth: options.requireAuth, ...guardOptions });

  // Keep the raw bytes: Fastify's JSON parser answers 400 for malformed JSON,
  // while §2.2 wants 200 + -32700, and it enforces its own 1 MiB limit before
  // the transport can answer the spec's 413.
  fastify.addContentTypeParser('application/json', { parseAs: 'buffer' }, (_request, body, done) => {
    done(null, body);
  });
  // Any other media type must reach the transport so it can answer 415 + -32600
  // itself instead of Fastify's own error envelope.
  fastify.addContentTypeParser('*', { parseAs: 'buffer' }, (_request, body, done) => {
    done(null, body);
  });

  const bridge = (handler: (req: any, res: any) => Promise<boolean>) => async (request: FastifyRequest, reply: FastifyReply) => {
    // Hand the raw bytes to the transport, which parses and enforces §2.2.
    if (request.body !== undefined) (request.raw as any).body = request.body;
    const handled = await handler(request.raw, reply.raw);
    if (!handled) {
      reply.callNotFound();
      return reply;
    }
    return reply;
  };

  fastify.route({
    method: ['POST', 'OPTIONS'],
    url: runtime.transportPath,
    // The transport owns the limit; give it one byte of headroom to answer 413.
    bodyLimit: runtime.maxBodyBytes + 1,
    handler: bridge(httpHandler),
  });
  fastify.route({
    method: 'GET',
    url: eventsPath,
    handler: bridge(sseHandler),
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
    attachWebSocket: () => {
      const attachment = attachWebSocket(fastify.server, {
        runtime,
        authToken: options.authToken,
        requireAuth: options.requireAuth,
        ...guardOptions,
      });
      runtime.setTransports(['http', 'sse', 'ws']);
      return attachment;
    },
    dispose: async () => {
      await runtime.dispose();
      deleteDescriptor(runtime.workspaceDir);
    },
  };
}

#!/usr/bin/env node
/**
 * Certifies the §8 production gate for the Express adapter: NODE_ENV=production
 * without a token answers 404 on /__oumv/rpc, the token-acknowledged instance
 * serves the handshake (fixtures v28, revision v1.32).
 *
 *   node certify-production.mjs --certify <oumv certify.js> --fixtures <json> --report <json>
 */
import express from 'express';
import { spawn } from 'node:child_process';
import { resolve } from 'node:path';
import { mountTokensafe } from './dist/index.js';

const arg = (name, fallback) => {
  const index = process.argv.indexOf(name);
  return index > -1 ? process.argv[index + 1] : fallback;
};
const certifyPath = resolve(arg('--certify', '../agent-oumv/packages/conformance/dist/cli/certify.js'));
const fixturesPath = resolve(arg('--fixtures', '../agent-oumv/fixtures/conformance-cases.json'));
const reportPath = resolve(arg('--report', 'certification/node-express-production.json'));
const token = process.env.OUMV_CERT_TOKEN || 'oumv-cert-token';

process.env.NODE_ENV = 'production';
delete process.env.TOKENSAFE_OUMV_AUTH_TOKEN;

const listen = (app) =>
  new Promise((resolveListen) => {
    const server = app.listen(0, '127.0.0.1', () => resolveListen(server));
  });

const makeApp = (authToken) => {
  const app = express();
  app.get('/api/orders', (_request, response) => response.json({ orders: [] }));
  mountTokensafe(app, authToken ? { authToken } : {});
  return app;
};

const locked = makeApp('');
const acked = makeApp(token);
const lockedServer = await listen(locked);
const ackedServer = await listen(acked);
const portOf = (server) => `http://127.0.0.1:${server.address().port}/__oumv/rpc`;

const code = await new Promise((resolveRun) => {
  const child = spawn(
    process.execPath,
    [
      certifyPath,
      '--adapter', 'node-express',
      '--framework', 'express',
      '--profile', 'backend',
      '--url', portOf(ackedServer),
      '--token', token,
      '--locked-url', portOf(lockedServer),
      '--production-only',
      '--fixtures', fixturesPath,
      '--report', reportPath,
    ],
    { stdio: 'inherit' }
  );
  child.on('exit', (exitCode) => resolveRun(exitCode ?? 1));
});

lockedServer.close();
ackedServer.close();
process.exit(code);

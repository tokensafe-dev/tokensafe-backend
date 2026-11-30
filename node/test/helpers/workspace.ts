import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);

/** Fixtures + runner live in the OUMV repo: a sibling checkout locally, OUMV_REPO in CI. */
const AGENT_OUMV = process.env.OUMV_REPO
  ? path.resolve(process.env.OUMV_REPO)
  : path.resolve(__dirname, '../../../../agent-oumv');
const CONFORMANCE_CJS = path.join(AGENT_OUMV, 'packages/conformance/dist/index.cjs');
const FIXTURES = path.join(AGENT_OUMV, 'fixtures/conformance-cases.json');

/** Paths for tests that drive the runner directly (transport certificates). */
export const CONFORMANCE_ENTRY = CONFORMANCE_CJS;
export const FIXTURES_PATH = FIXTURES;

export const hasConformanceRunner = fs.existsSync(CONFORMANCE_CJS) && fs.existsSync(FIXTURES);

export const EDIT_SOURCE = 'export const value = 41;\n';
export const EDIT_REPLACEMENT = 'export const value = 42;\n';
export const BROKEN_SOURCE = 'export function Broken( {\n';
export const FIXTURE_SOURCE = 'export function value() {\n  return 41;\n}\n';
export const SYMBOL_SOURCE = 'export function value() {\n  return 41;\n}\n';
export const SYMBOL_REPLACEMENT = 'export function value() {\n  return 42;\n}\n';
export const DELETE_SOURCE = 'export const deleteMe = true;\n';
export const RENAME_SOURCE = 'export const renameMe = true;\n';

export const sha = (content: string) =>
  'sha256:' + crypto.createHash('sha256').update(content, 'utf-8').digest('hex');

export interface Workspace {
  dir: string;
  markers: Record<string, string>;
  cleanup: () => void;
}

/** Temp workspace with the files the fixtures edit (reset per suite). */
export function createWorkspace(): Workspace {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'oumv-node-cert-'));
  fs.writeFileSync(path.join(dir, 'fixture.js'), FIXTURE_SOURCE);
  fs.writeFileSync(path.join(dir, 'edit_target.js'), EDIT_SOURCE);
  fs.writeFileSync(path.join(dir, 'symbol_target.js'), SYMBOL_SOURCE);
  fs.writeFileSync(path.join(dir, 'delete_target.js'), DELETE_SOURCE);
  fs.writeFileSync(path.join(dir, 'rename_source.js'), RENAME_SOURCE);
  // §12 path jail: a symlink inside the workspace pointing outside it must be
  // refused; the outside target is a real file so the link resolves.
  const outside = path.join(dir, '..', `${path.basename(dir)}_outside.txt`);
  fs.writeFileSync(outside, 'SECRET\n');
  fs.symlinkSync(`../${path.basename(dir)}_outside.txt`, path.join(dir, '__oumv_conformance_symlink.txt'));
  const overrides = {
      fixtureFile: 'fixture.js',
      missingFile: 'missing.js',
      editTarget: 'edit_target.js',
      newFile: 'created_new_file.js',
      editVersion: sha(EDIT_SOURCE),
      editContent: EDIT_REPLACEMENT,
    editContentVersion: sha(EDIT_REPLACEMENT),
    patchReplacement: `${EDIT_REPLACEMENT}\n// patched by conformance\n`,
      brokenContent: BROKEN_SOURCE,
      l2Target: 'GET /api/orders',
      l3Target: 'edit_target.js',
      verifyTarget: 'GET /api/orders',
      symbolFile: 'symbol_target.js',
      symbolName: 'value',
      symbolReplacement: SYMBOL_REPLACEMENT,
      symbolVersion: sha(SYMBOL_SOURCE),
      symbolFileContent: SYMBOL_REPLACEMENT,
      deleteFile: 'delete_target.js',
      deleteVersion: sha(DELETE_SOURCE),
      renameSource: 'rename_source.js',
      renameTarget: 'rename_target.js',
      renameVersion: sha(RENAME_SOURCE),
      sandboxTarget: 'POST /__oumv_sandbox_probe',
      // Batch files carry a `.js` name so the syntax pre-flight actually parses
      // them (the .py defaults would be "skipped" and prove nothing).
      batchFileA: 'batch_a.js',
      batchFileB: 'batch_b.js',
      batchContent: 'export const batch = true;\n',
      symlinkFile: '__oumv_conformance_symlink.txt',
      symlinkOutside: `../${path.basename(dir)}_outside.txt`,
  };
  // A marker the overrides do not name must still resolve: the runner defaults
  // everything it knows (wire 1.5.0 batch paths included), so an undefined
  // marker can never reach a request as the literal "undefined".
  const defaults = hasConformanceRunner ? require(CONFORMANCE_CJS).defaultMarkers() : {};
  return {
    dir,
    markers: { ...defaults, ...overrides } as Record<string, string>,
    cleanup: () => {
      fs.rmSync(outside, { force: true });
      fs.rmSync(dir, { recursive: true, force: true });
    },
  };
}

export interface FixtureRun {
  report: any;
}

/** Runs the language-neutral fixtures over HTTP and writes the report when asked. */
export async function runFixtures(
  url: string,
  markers: Record<string, string>,
  adapterName: string,
  framework: string,
  /** Report file stem when it must differ from the adapter name (read-only runs). */
  reportName?: string,
  /** Enables the discovery family against the seeded registry. */
  discovery?: DiscoveryOptions
): Promise<FixtureRun> {
  const { loadFixtures, runFixtureSuite, httpTransport, defaultMarkers } = require(CONFORMANCE_CJS);
  const transport = httpTransport({ url });
  // Capability cases run only for claims the runtime actually makes.
  const handshake = await transport.request({ jsonrpc: '2.0', id: 'certify-handshake', method: 'oumv/handshake', params: {} });
  const capabilities = (handshake.result as any)?.capabilities;
  const negotiatedVersion = (handshake.result as any)?.protocolVersion;
  const report = await runFixtureSuite(transport, loadFixtures(FIXTURES), { ...defaultMarkers(), ...markers }, {
    adapterName,
    framework,
    environment: { transport: 'http', node: process.version },
    capabilities,
    negotiatedVersion,
    ...(discovery ? { profile: 'backend', discovery } : {}),
  });
  const outDir = process.env.CERT_OUT_DIR;
  if (outDir) {
    fs.mkdirSync(outDir, { recursive: true });
    const stem = reportName ?? adapterName;
    fs.writeFileSync(path.join(outDir, `${stem.replace(/[/\\]/g, '-')}.json`), JSON.stringify(report, null, 2) + '\n');
  }
  return { report };
}

export function reportPath(adapterName: string): string {
  return path.join(process.env.CERT_OUT_DIR ?? '', `${adapterName}.json`);
}

/** A loopback port reserved and released just before the server binds it. */
export async function reservedPort(): Promise<number> {
  const net = await import('node:net');
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.once('error', reject);
    server.listen(0, '127.0.0.1', () => {
      const address = server.address();
      const port = typeof address === 'object' && address ? address.port : 0;
      server.close(() => resolve(port));
    });
  });
}

export interface DiscoveryOptions {
  workspace: string;
  home: string;
  baseUrl: string;
}

/**
 * Seeds the §9.2 registry with the other profile before the runtime is mounted,
 * so the discovery case proves read-modify-write instead of a fresh file.
 * Returns the home directory the adapter must see via TOKENSAFE_HOME.
 */
export function prepareDiscovery(workspaceDir: string): { home: string; cleanup: () => void } {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'oumv-discovery-home-'));
  const root = fs.realpathSync(workspaceDir);
  const digest = crypto.createHash('sha256').update(root, 'utf-8').digest('hex').slice(0, 16);
  const registryPath = path.join(home, 'runtimes', `${digest}.json`);
  fs.mkdirSync(path.dirname(registryPath), { recursive: true });
  const registry = {
    workspaceRoot: root,
    frontend: {
      type: 'frontend',
      name: 'conformance-frontend',
      version: '0.0.0-conformance',
      url: 'http://127.0.0.1:1/__oumv/rpc',
      capabilities: { observeLevels: ['L0'], transports: ['http'] },
    },
    updatedAt: 0,
  };
  fs.writeFileSync(registryPath, JSON.stringify(registry, null, 2) + '\n', { mode: 0o600 });
  fs.chmodSync(registryPath, 0o600);
  process.env.TOKENSAFE_HOME = home;
  return { home, cleanup: () => fs.rmSync(home, { recursive: true, force: true }) };
}

import fs from 'node:fs';
import path from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';
import { OumvRuntime, checkSyntax, extractSymbolRange, parseVerifyTarget } from '../src/runtime.js';
import { resolveWorkspacePath } from '../src/paths.js';
import { createWorkspace, sha, SYMBOL_REPLACEMENT } from './helpers/workspace.js';

describe('OumvRuntime core', () => {
  let cleanup = () => {};
  afterEach(() => cleanup());

  it('narrows advertised capabilities to the request', () => {
    const runtime = new OumvRuntime({ workspaceDir: process.cwd() });
    const full: any = runtime.handshake({});
    expect(full.capabilities.observe.levels).toHaveLength(5);
    expect(full.sessionId).toMatch(/^sess-/);
    expect(full.profile).toBe('backend');

    const narrowed: any = runtime.handshake({
      requestedCapabilities: { observe: { levels: ['L0', 'L1'], formats: ['json', 'yaml'] } },
    });
    expect(narrowed.capabilities.observe.levels).toEqual(['L0', 'L1']);
    // yaml is not implemented: the request is filtered, not echoed.
    expect(narrowed.capabilities.observe.formats).toEqual(['json']);
  });

  it('refuses unknown observe levels and formats', () => {
    const runtime = new OumvRuntime({ workspaceDir: process.cwd() });
    const codeOf = (fn: () => unknown) => {
      try {
        fn();
        return 0;
      } catch (error: any) {
        return error.code;
      }
    };
    expect(codeOf(() => runtime.observe({ level: 'L9' }))).toBe(-32006);
    expect(codeOf(() => runtime.observe({ level: 'L0', format: 'yaml' }))).toBe(-32006);
  });

  it('enforces the guard order: jail -> missing -> syntax -> version -> OCC', async () => {
    const workspace = createWorkspace();
    cleanup = workspace.cleanup;
    const runtime = new OumvRuntime({ workspaceDir: workspace.dir });

    const attempt = async (params: Record<string, any>) => {
      try {
        await runtime.applyEdit(params);
        return 'ok';
      } catch (error: any) {
        return error.code;
      }
    };

    // A traversal path wins over everything else, even when the file is missing.
    expect(await attempt({ path: '../outside.js', replacement: 'x', expectedVersion: 'sha256:' + '0'.repeat(64) })).toBe(-32003);
    expect(await attempt({ path: 'missing.js', replacement: 'x', expectedVersion: 'sha256:' + '0'.repeat(64) })).toBe(-32009);
    expect(await attempt({ path: 'edit_target.js', replacement: 'export function Broken( {\n' })).toBe(-32002);
    expect(await attempt({ path: 'edit_target.js', replacement: 'export const value = 1;\n' })).toBe(-32011);
    expect(
      await attempt({ path: 'edit_target.js', replacement: 'export const value = 1;\n', expectedVersion: 'sha256:' + '0'.repeat(64) })
    ).toBe(-32001);

    // The same order holds for patch, symbol and every batch item: a stale version
    // paired with broken syntax answers -32002 (guard 3), never -32001 (guard 5).
    const stale = 'sha256:' + '0'.repeat(64);
    expect(
      await attempt({
        path: 'edit_target.js',
        mode: 'patch',
        hunks: [{ target: 'export const value = 41;', replacement: 'export function Broken( {' }],
        expectedVersion: stale,
      })
    ).toBe(-32002);
    expect(
      await attempt({
        path: 'symbol_target.js',
        mode: 'symbol',
        symbol: 'value',
        replacement: 'export function Broken( {',
        expectedVersion: stale,
      })
    ).toBe(-32002);
    expect(
      await attempt({
        edits: [
          { path: 'edit_target.js', mode: 'replace', replacement: 'export function Broken( {', expectedVersion: stale },
        ],
      })
    ).toBe(-32002);
  });

  it('refuses a scoped edit without mode instead of overwriting the file', async () => {
    // P0: mode defaulted to replace, so a symbol edit wrote the snippet as the
    // WHOLE file; the file below proves no byte was written.
    const workspace = createWorkspace();
    cleanup = workspace.cleanup;
    const runtime = new OumvRuntime({ workspaceDir: workspace.dir });
    const file = `${workspace.dir}/symbol_target.js`;
    const before = fs.readFileSync(file, 'utf-8');
    const version = sha(before);

    const editFailure = async (params: Record<string, any>) => {
      try {
        await runtime.applyEdit(params);
        return { code: 0 };
      } catch (error: any) {
        return { code: error.code, reason: error.data?.reason };
      }
    };
    const previewFailure = (params: Record<string, any>) => {
      try {
        runtime.previewEdit(params);
        return { code: 0 };
      } catch (error: any) {
        return { code: error.code, reason: error.data?.reason };
      }
    };

    for (const mode of [undefined, 'replace']) {
      const extra = mode ? { mode } : {};
      expect(
        await editFailure({
          path: 'symbol_target.js',
          symbol: 'value',
          replacement: SYMBOL_REPLACEMENT,
          expectedVersion: version,
          ...extra,
        })
      ).toEqual({ code: -32602, reason: 'mode_required_with_symbol' });
      expect(
        previewFailure({
          path: 'symbol_target.js',
          symbol: 'value',
          replacement: SYMBOL_REPLACEMENT,
          expectedVersion: version,
          ...extra,
        })
      ).toEqual({ code: -32602, reason: 'mode_required_with_symbol' });
    }
    expect(fs.readFileSync(file, 'utf-8')).toBe(before);

    // hunks and renameTo are ignored by replace for the same reason.
    expect(
      (
        await editFailure({
          path: 'edit_target.js',
          hunks: [{ target: '41', replacement: '42' }],
          expectedVersion: sha('export const value = 41;\n'),
        })
      ).reason
    ).toBe('mode_required_with_hunks');
    expect(
      (
        await editFailure({
          path: 'rename_source.js',
          renameTo: 'renamed.js',
          expectedVersion: sha('export const renameMe = true;\n'),
        })
      ).reason
    ).toBe('mode_required_with_rename_to');
  });

  it('refuses a build command outside the allowlist', async () => {
    // §14.3: `oumv/build` runs executable code, so a client-supplied command must
    // be allowlisted; the host default is never subject to the client list.
    const workspace = createWorkspace();
    cleanup = workspace.cleanup;
    const runtime = new OumvRuntime({ workspaceDir: workspace.dir });

    const refusal = await runtime.build({ command: 'sh -c echo pwned' }).catch((error: any) => error);
    expect(refusal.code).toBe(-32003);
    expect(refusal.data).toMatchObject({ reason: 'build_command_not_allowed' });

    const baseline = await runtime.build({ command: 'false' });
    expect(baseline.status).toBe('failed');

    fs.mkdirSync(`${workspace.dir}/.tokensafe`, { recursive: true });
    fs.writeFileSync(
      `${workspace.dir}/.tokensafe/oumv.json`,
      JSON.stringify({ build: { allowlist: ['node -e process.exit(0)'] } }),
      'utf-8'
    );
    const blockedDefault = await runtime.build({ command: 'node -e process.exit(0)' }).catch((error: any) => error);
    expect(blockedDefault.code).toBe(-32003);

    const prevAllow = process.env.TOKENSAFE_OUMV_ALLOW_REPO_BUILD;
    process.env.TOKENSAFE_OUMV_ALLOW_REPO_BUILD = '1';
    try {
      const allowed = await runtime.build({ command: 'node -e process.exit(0)' });
      expect(allowed.status).toBe('passed');
    } finally {
      if (prevAllow === undefined) delete process.env.TOKENSAFE_OUMV_ALLOW_REPO_BUILD;
      else process.env.TOKENSAFE_OUMV_ALLOW_REPO_BUILD = prevAllow;
    }
  });

  it('creates a new file with mode=create and never overwrites', async () => {
    const workspace = createWorkspace();
    cleanup = workspace.cleanup;
    const runtime = new OumvRuntime({ workspaceDir: workspace.dir });

    const created: any = await runtime.applyEdit({
      path: 'lib/created.js',
      replacement: 'export const created = true;\n',
      mode: 'create',
    });
    expect(created.created).toBe(true);
    expect(created.status).toBe('APPLIED');
    expect(fs.existsSync(`${workspace.dir}/lib/created.js`)).toBe(true);

    let code = 0;
    try {
      await runtime.applyEdit({ path: 'lib/created.js', replacement: 'x = 1;\n', mode: 'create' });
    } catch (error: any) {
      code = error.code;
    }
    expect(code).toBe(-32001);

    code = 0;
    try {
      await runtime.applyEdit({
        path: 'lib/other.js',
        replacement: 'x = 1;\n',
        mode: 'create',
        expectedVersion: 'sha256:' + '0'.repeat(64),
      });
    } catch (error: any) {
      code = error.code;
    }
    expect(code).toBe(-32011);
  });

  it('rejects credential files even inside the workspace', () => {
    const workspace = createWorkspace();
    cleanup = workspace.cleanup;
    try {
      resolveWorkspacePath('.env', workspace.dir);
      throw new Error('expected a security violation');
    } catch (error: any) {
      expect(error.code).toBe(-32003);
    }
  });

  it('rejects unknown session ids with session_expired data', async () => {
    const { Dispatcher } = await import('../src/transport/dispatcher.js');
    const runtime = new OumvRuntime({ workspaceDir: process.cwd() });
    const response = await new Dispatcher(runtime).dispatch({
      jsonrpc: '2.0',
      id: 1,
      method: 'oumv/observe',
      params: { level: 'L0', sessionId: 'sess-missing' },
    });
    expect(response.error?.code).toBe(-32011);
    expect(response.error?.data?.reason).toBe('session_expired');
  });

  it('answers unknown methods with -32601', async () => {
    const { Dispatcher } = await import('../src/transport/dispatcher.js');
    const runtime = new OumvRuntime({ workspaceDir: process.cwd() });
    const response = await new Dispatcher(runtime).dispatch({ jsonrpc: '2.0', id: 2, method: 'oumv/nope' });
    expect(response.error?.code).toBe(-32601);
  });

  it('slices a symbol declaration and reports its line range', () => {
    const source = ['// header', 'export function value() {', '  return 41;', '}', '', 'export const other = 1;'].join('\n');
    const slice = extractSymbolRange(source, 'value');
    expect(slice?.source).toContain('return 41');
    expect(slice?.startLine).toBe(2);
    expect(slice?.endLine).toBe(4);
    expect(extractSymbolRange(source, 'absent')).toBeUndefined();
  });

  it('parses verify targets and keeps the method explicit', () => {
    expect(parseVerifyTarget('GET /api/orders')).toEqual({ method: 'GET', url: '/api/orders' });
    expect(parseVerifyTarget('/health')).toEqual({ method: 'POST', url: '/health' });
  });

  it('skips the syntax guard for non-JS paths', () => {
    expect(checkSyntax('data.json', '{ broken').status).toBe('skipped');
    expect(checkSyntax('app.ts', 'const x: number = 1;\n').status).toBe('passed');
    try {
      checkSyntax('app.ts', 'const = ;');
      throw new Error('expected a syntax error');
    } catch (error: any) {
      expect(error.code).toBe(-32002);
    }
  });

  it('records traces and derives causality only from them', () => {
    const runtime = new OumvRuntime({ workspaceDir: process.cwd() });
    const before: any = runtime.understand({ query: 'causality', target: 'GET /api/orders' });
    expect(before.causality.observed).toBe(false);
    expect(before.causality.traceCount).toBe(0);

    runtime.recordTrace({
      method: 'GET',
      path: '/api/orders',
      route: '/api/orders',
      handler: 'handler',
      statusCode: 200,
      durationMs: 3.5,
    });
    const after: any = runtime.understand({ query: 'causality', target: 'GET /api/orders' });
    expect(after.causality.observed).toBe(true);
    expect(after.causality.rootCause).toBe('GET /api/orders -> 200');

    const l4: any = runtime.observe({ level: 'L4' });
    expect(l4.data.traces).toHaveLength(1);
    expect(l4.data.traceCount).toBe(1);
  });

  it('publishes a state event on an applied edit and replays it by monotonic id', async () => {
    const workspace = createWorkspace();
    cleanup = workspace.cleanup;
    const runtime = new OumvRuntime({ workspaceDir: workspace.dir });

    const seen: any[] = [];
    const unsubscribe = runtime.subscribeEvents((event) => seen.push(event));

    const relative = 'state_target.js';
    const content = 'const value = 1;\n';
    fs.writeFileSync(path.join(workspace.dir, relative), content);

    const result: any = await runtime.applyEdit({
      path: relative,
      mode: 'patch',
      expectedVersion: sha(content),
      hunks: [{ target: 'value = 1', replacement: 'value = 2' }],
    });

    expect(result.status).toBe('APPLIED');
    expect(seen).toHaveLength(1);
    expect(seen[0]).toMatchObject({
      id: 1,
      type: 'state',
      data: { path: relative, operation: 'patch', version: result.newVersion },
    });
    expect(runtime.eventsSince(0)).toHaveLength(1);
    expect(runtime.eventsSince(1)).toHaveLength(0);

    unsubscribe();
    runtime.recordState(relative, String(result.newVersion), 'patch');
    expect(seen).toHaveLength(1); // a closed subscription receives nothing
  });

  it('runs verify inside the adopter DB sandbox and reports the observed rollback', async () => {
    const workspace = createWorkspace();
    cleanup = workspace.cleanup;
    let executed = 0;
    let rolledBack = false;
    const runtime = new OumvRuntime({
      workspaceDir: workspace.dir,
      sandbox: {
        db: {
          run: async (fn) => {
            const result = await fn();
            rolledBack = true;
            return { result, rolledBack: true, queries: 3 };
          },
        },
      },
    });
    runtime.setHandler((req, res) => {
      executed += 1;
      res.setHeader('x-dry-run', String(req.headers['x-tokensafe-dry-run'] ?? ''));
      res.statusCode = 200;
      res.end('{"ok":true}');
    });

    const result: any = await runtime.verify({
      target: 'POST /api/items',
      sandbox: { mode: 'rollback' },
    });

    expect(executed).toBe(1);
    expect(rolledBack).toBe(true);
    expect(result.rolledBack).toBe(true);
    expect(result.rollbackStatus).toBe('verified');
    expect(result.dbDiff).toEqual({ rollback: true, queries: 3, driver: 'app-hook' });
    expect(result.scope.notExecuted).not.toContain('persistent database state');

    const handshake: any = runtime.handshake({});
    expect(handshake.capabilities.verify.sandboxRollback).toBe(true);
    expect(handshake.capabilities.transports).toContain('http');
  });

  it('refuses a sandbox request when no hook is configured', async () => {
    const runtime = new OumvRuntime({ workspaceDir: process.cwd() });
    runtime.setHandler((_req, res) => {
      res.statusCode = 200;
      res.end('{}');
    });
    await expect(runtime.verify({ target: 'GET /', sandbox: { mode: 'rollback' } })).rejects.toThrow(
      /UNSUPPORTED_CAPABILITY/
    );
    await expect(runtime.verify({ target: 'GET /', sandbox: { mode: 'rollback' } })).rejects.toMatchObject({
      code: -32006,
      data: { reason: 'capability_not_advertised' },
    });
    const handshake: any = runtime.handshake({});
    expect(handshake.capabilities.verify.sandboxRollback).toBe(false);
  });

  describe('§14.2 query workspace policy (wire 1.6.0)', () => {
    const hook = {
      db: {
        query: async () => ({ columns: ['1'], rows: [[1]] }),
      },
    };

    it('answers columns/rows when no policy disables query', async () => {
      const runtime = new OumvRuntime({ workspaceDir: process.cwd(), sandbox: hook });

      const result: any = await runtime.query({ sql: 'SELECT 1' });

      expect(result.columns).toEqual(['1']);
      expect(result.rows).toEqual([[1]]);
      expect(result.rowCount).toBe(1);
    });

    it('rejects with -32007 query_disabled when the policy forbids it', async () => {
      const runtime = new OumvRuntime({
        workspaceDir: process.cwd(),
        sandbox: hook,
        permissions: { query: false },
      });

      await expect(runtime.query({ sql: 'SELECT 1' })).rejects.toMatchObject({
        code: -32007,
        data: { reason: 'query_disabled' },
      });
    });

    it('checks the policy before the missing-hook gate', async () => {
      const runtime = new OumvRuntime({ workspaceDir: process.cwd(), permissions: { query: false } });

      await expect(runtime.query({ sql: 'SELECT 1' })).rejects.toMatchObject({ code: -32007 });
    });

    it('still answers -32006 when no hook is configured and no policy forbids it', async () => {
      const runtime = new OumvRuntime({ workspaceDir: process.cwd() });

      await expect(runtime.query({ sql: 'SELECT 1' })).rejects.toMatchObject({ code: -32006 });
    });
  });

  describe('§8 result versioning (wire 1.6.0)', () => {
    it('carries a workspace digest and answers ifVersion honestly', () => {
      const workspace = createWorkspace();
      cleanup = workspace.cleanup;
      const runtime = new OumvRuntime({ workspaceDir: workspace.dir });

      const observed: any = runtime.observe({ level: 'L0' });
      const digest = observed.workspaceVersion;
      expect(digest).toMatch(/^sha256:[a-f0-9]{64}$/);

      // Match: the cached copy is fresh, so the answer is the short envelope.
      const short: any = runtime.observe({ level: 'L1', ifVersion: digest });
      expect(short.unchanged).toBe(true);
      expect(short.workspaceVersion).toBe(digest);

      // A touched file invalidates the caller's token with -32010.
      fs.writeFileSync(path.join(workspace.dir, 'touched.js'), 'export const v = 1;\n');
      const fresh: any = runtime.observe({ level: 'L0' });
      expect(fresh.workspaceVersion).not.toBe(digest);
      expect(() => runtime.observe({ level: 'L0', ifVersion: digest })).toThrowError(/STALE_RESOURCE_VERSION/);
      try {
        runtime.observe({ level: 'L0', ifVersion: digest });
      } catch (err: any) {
        expect(err.code).toBe(-32010);
        expect(err.data.reason).toBe('stale_version');
        expect(err.data.current).toBe(fresh.workspaceVersion);
      }

      const understood: any = runtime.understand({ query: 'causality' });
      expect(understood.workspaceVersion).toBe(fresh.workspaceVersion);
      const uShort: any = runtime.understand({ query: 'causality', ifVersion: fresh.workspaceVersion });
      expect(uShort.unchanged).toBe(true);
    });
  });
  describe('wire 1.7.0 inline verify and -32009 hints', () => {
    it('runs an inline verify and reports the verdict beside the applied edit', async () => {
      const workspace = createWorkspace();
      cleanup = workspace.cleanup;
      const runtime = new OumvRuntime({ workspaceDir: workspace.dir });
      runtime.setHandler((_req, res) => {
        res.statusCode = 201;
        res.end('{"ok":true}');
      });
      const relative = 'inline_verify.js';
      const content = 'export const value = 1;\n';
      const replacement = 'export const value = 2;\n';
      fs.writeFileSync(path.join(workspace.dir, relative), content);

      const result: any = await runtime.applyEdit({
        path: relative,
        mode: 'replace',
        replacement,
        expectedVersion: sha(content),
        verify: { target: 'POST /api/items', payload: { title: 'x' } },
      });
      await runtime.dispose();

      expect(result.status).toBe('APPLIED');
      expect(result.verify).toMatchObject({ status: 'passed', statusCode: 201 });
      expect(result.verifyError).toBeUndefined();
      expect(fs.readFileSync(path.join(workspace.dir, relative), 'utf-8')).toBe(replacement);
    });

    it('reports verifyError and never rolls the edit back', async () => {
      const workspace = createWorkspace();
      cleanup = workspace.cleanup;
      // No application handler is mounted: the probe cannot run.
      const runtime = new OumvRuntime({ workspaceDir: workspace.dir });
      const relative = 'no_rollback.js';
      const content = 'export const value = 1;\n';
      const replacement = 'export const value = 2;\n';
      fs.writeFileSync(path.join(workspace.dir, relative), content);

      const result: any = await runtime.applyEdit({
        path: relative,
        mode: 'replace',
        replacement,
        expectedVersion: sha(content),
        verify: { target: 'GET /health' },
      });
      await runtime.dispose();

      expect(result.status).toBe('APPLIED');
      expect(result.newVersion).toBe(sha(replacement));
      expect(result.verify).toBeUndefined();
      expect(result.verifyError).toMatchObject({ code: -32008 });
      expect(fs.readFileSync(path.join(workspace.dir, relative), 'utf-8')).toBe(replacement);
    });

    it('refuses verify on the batch envelope before any write', async () => {
      const workspace = createWorkspace();
      cleanup = workspace.cleanup;
      const runtime = new OumvRuntime({ workspaceDir: workspace.dir });
      const target = 'batch_inline.js';

      await expect(
        runtime.applyEdit({
          edits: [{ path: target, mode: 'create', replacement: 'export const batch = true;\n' }],
          verify: { target: 'GET /health' },
        })
      ).rejects.toMatchObject({ code: -32011, data: { reason: 'verify_not_batchable' } });

      // A refused batch is refused before staging: no file, no state event.
      expect(fs.existsSync(path.join(workspace.dir, target))).toBe(false);
      expect(runtime.eventsSince(0)).toHaveLength(0);
    });

    it('replays an idempotency key only while the params are identical', async () => {
      const workspace = createWorkspace();
      cleanup = workspace.cleanup;
      const runtime = new OumvRuntime({ workspaceDir: workspace.dir });
      const params = {
        path: 'idem_create.js',
        mode: 'create',
        replacement: 'export const idem = 1;\n',
        idempotencyKey: 'idem-key-1',
        sessionId: 'sess-idem',
      };

      const first: any = await runtime.applyEdit(params);
      expect(first.status).toBe('APPLIED');
      // A retry may carry a new requestId: still the same mutation.
      const replay: any = await runtime.applyEdit({ ...params, requestId: 'retry-request' });
      expect(replay.newVersion).toBe(first.newVersion);
      expect(replay.created).toBe(true);

      // A different payload under the same key must not replay.
      await expect(
        runtime.applyEdit({ ...params, replacement: 'export const idem = 2;\n' })
      ).rejects.toMatchObject({ code: -32001, data: { reason: 'idempotency_key_reused' } });
    });

    it('writes batch items atomically and restores the first when a later write fails', async () => {
      const workspace = createWorkspace();
      cleanup = workspace.cleanup;
      const runtime = new OumvRuntime({ workspaceDir: workspace.dir });
      const first = 'batch_atomic_a.js';
      const second = 'locked/batch_atomic_b.js';
      const before = 'export const a = 1;\n';
      const beforeSecond = 'export const b = 1;\n';
      fs.writeFileSync(path.join(workspace.dir, first), before);
      fs.mkdirSync(path.join(workspace.dir, 'locked'));
      fs.writeFileSync(path.join(workspace.dir, second), beforeSecond);
      // The second write cannot create its temp file in a read-only directory.
      fs.chmodSync(path.join(workspace.dir, 'locked'), 0o555);
      try {
        await expect(
          runtime.applyEdit({
            edits: [
              { path: first, mode: 'replace', replacement: 'export const a = 2;\n', expectedVersion: sha(before) },
              { path: second, mode: 'replace', replacement: 'export const b = 2;\n', expectedVersion: sha(beforeSecond) },
            ],
          })
        ).rejects.toMatchObject({ code: -32603, data: { rolledBack: true } });
      } finally {
        fs.chmodSync(path.join(workspace.dir, 'locked'), 0o755);
      }
      // The first item was written, then rolled back atomically to the old bytes.
      expect(fs.readFileSync(path.join(workspace.dir, first), 'utf-8')).toBe(before);
      expect(fs.readFileSync(path.join(workspace.dir, second), 'utf-8')).toBe(beforeSecond);
    });

    it('answers -32011 verify_not_batchable over JSON-RPC and writes nothing', async () => {
      const workspace = createWorkspace();
      cleanup = workspace.cleanup;
      const runtime = new OumvRuntime({ workspaceDir: workspace.dir });
      const relative = 'batch_rpc.js';
      const content = 'export const value = 1;\n';
      fs.writeFileSync(path.join(workspace.dir, relative), content);

      const { Dispatcher } = await import('../src/transport/dispatcher.js');
      const sessionId = String((runtime.handshake({}) as any).sessionId);
      const response = await new Dispatcher(runtime).dispatch({
        jsonrpc: '2.0',
        id: 7,
        method: 'oumv/applyEdit',
        params: {
          edits: [{ path: relative, mode: 'replace', replacement: 'export const value = 2;\n', expectedVersion: sha(content) }],
          verify: { target: 'GET /health' },
          sessionId,
        },
      });

      expect(response.error?.code).toBe(-32011);
      expect(response.error?.data?.reason).toBe('verify_not_batchable');
      expect(fs.readFileSync(path.join(workspace.dir, relative), 'utf-8')).toBe(content);
    });

    it('names the nearest lines and a window when a patch target is absent', async () => {
      const workspace = createWorkspace();
      cleanup = workspace.cleanup;
      const runtime = new OumvRuntime({ workspaceDir: workspace.dir });
      const relative = 'nearest.js';
      const content = '// app\nexport function value() {\n  return 1; // expected\n}\n';
      fs.writeFileSync(path.join(workspace.dir, relative), content);

      let error: any;
      try {
        await runtime.applyEdit({
          path: relative,
          mode: 'patch',
          expectedVersion: sha(content),
          hunks: [{ target: '  return 2; // wanted', replacement: '  return 3;' }],
        });
      } catch (err: any) {
        error = err;
      }

      expect(error.code).toBe(-32009);
      expect(error.data.reason).toBe('target_not_found');
      expect(error.data.nearest[0].line).toBe(3);
      expect(error.data.nearest[0].text).toContain('return 1');
      expect(error.data.suggestedWindow.startLine).toBeLessThanOrEqual(3);
      expect(error.data.suggestedWindow.endLine).toBeGreaterThanOrEqual(3);
      // A failed hunk never writes.
      expect(fs.readFileSync(path.join(workspace.dir, relative), 'utf-8')).toBe(content);
    });

    it('relocates a windowed patch target that is unique in the file and reports the move', async () => {
      const workspace = createWorkspace();
      cleanup = workspace.cleanup;
      const runtime = new OumvRuntime({ workspaceDir: workspace.dir });
      const relative = 'window_miss.js';
      const content = 'export const a = 1;\nexport const b = 2;\nexport const value = 41;\n';
      fs.writeFileSync(path.join(workspace.dir, relative), content);

      const result: any = await runtime.applyEdit({
        path: relative,
        mode: 'patch',
        expectedVersion: sha(content),
        hunks: [{ target: 'export const value = 41;', replacement: 'export const value = 42;', startLine: 1, endLine: 1 }],
      });

      expect(result.status).toBe('APPLIED');
      expect(result.relocated).toEqual([{ hunk: 0, declaredStart: 1, declaredEnd: 1, actualLine: 3 }]);
      expect(fs.readFileSync(path.join(workspace.dir, relative), 'utf-8')).toContain('export const value = 42;');
    });

    it('keeps -32009 naming every location when the target outside the window is not unique', async () => {
      const workspace = createWorkspace();
      cleanup = workspace.cleanup;
      const runtime = new OumvRuntime({ workspaceDir: workspace.dir });
      const relative = 'window_miss_two.js';
      const content = '// one\n// two\nexport const a = 41;\nexport const a = 41;\n';
      fs.writeFileSync(path.join(workspace.dir, relative), content);

      let error: any;
      try {
        await runtime.applyEdit({
          path: relative,
          mode: 'patch',
          expectedVersion: sha(content),
          hunks: [{ target: 'export const a = 41;', replacement: 'x', startLine: 1, endLine: 2 }],
        });
      } catch (err: any) {
        error = err;
      }

      expect(error.code).toBe(-32009);
      expect(error.data.reason).toBe('target_not_found');
      expect(error.data.occurrences.map((o: any) => o.line)).toEqual([3, 4]);
      expect(fs.readFileSync(path.join(workspace.dir, relative), 'utf-8')).toBe(content);
    });

    it('advertises mutate.inlineVerify on 1.11.0 and still refuses 1.12.0', () => {
      const runtime = new OumvRuntime({ workspaceDir: process.cwd() });
      const handshake: any = runtime.handshake({ protocolVersion: '1.11.0' });
      expect(handshake.protocolVersion).toBe('1.11.0');
      expect(handshake.runtimeInfo.workspaceRoot).toBeTruthy();
      expect(handshake.capabilities.mutate.inlineVerify).toBe(true);
      expect(handshake.capabilities.sessions.rateLimit).toBe(true);
      expect(handshake.rateLimit).toEqual({ requests: 600, windowSeconds: 60 });
      expect(() => runtime.handshake({ protocolVersion: '1.12.0' })).toThrowError(/UNSUPPORTED_CAPABILITY/);
    });

    it('refuses the fourth request in a session that asked for a budget of three', async () => {
      const runtime = new OumvRuntime({ workspaceDir: process.cwd() });
      const handshake: any = runtime.handshake({ protocolVersion: '1.10.0', rateLimitRequests: 3 });
      expect(handshake.rateLimit).toEqual({ requests: 3, windowSeconds: 60 });
      const { Dispatcher } = await import('../src/transport/dispatcher.js');
      const dispatcher = new Dispatcher(runtime);
      const call = () =>
        dispatcher.dispatch({
          jsonrpc: '2.0',
          id: 'observe',
          method: 'oumv/observe',
          params: { level: 'L0', sessionId: handshake.sessionId },
        } as any);
      for (let index = 0; index < 3; index += 1) {
        const allowed: any = await call();
        expect(allowed.error).toBeUndefined();
      }
      const refused: any = await call();
      expect(refused.error.code).toBe(-32012);
      expect(refused.error.data.reason).toBe('rate_limited');
      expect(refused.error.data.retryAfterMs).toBeGreaterThan(0);
    });

    it('runs allowlisted quoted oumv/build commands without shell interpolation', async () => {
      const workspace = createWorkspace();
      cleanup = workspace.cleanup;
      const runtime = new OumvRuntime({
        workspaceDir: workspace.dir,
        buildAllowlist: ['node -e "console.log(process.argv[1])" $(echo pwned)'],
      });
      const built: any = await runtime.build({
        command: 'node -e "console.log(process.argv[1])" $(echo pwned)',
      });
      expect(built.status).toBe('passed');
    });

    it('blocks adversarial SQL in oumv/query', async () => {
      const workspace = createWorkspace();
      cleanup = workspace.cleanup;
      const executed: string[] = [];
      const runtime = new OumvRuntime({
        workspaceDir: workspace.dir,
        sandbox: {
          db: {
            query: async (sql) => {
              executed.push(sql);
              return { columns: ['ok'], rows: [[1]] };
            },
          },
        },
      });
      for (const badSql of [
        "SELECT 'a\\'; COMMIT; DROP TABLE users; --'",
        'PRAGMA query_only(0)',
        'PRAGMA journal_mode(WAL)',
        'PRAGMA writable_schema = 1',
        'WITH d AS (DELETE FROM items RETURNING id) SELECT * FROM d',
        'SELECT /* ; */ 1; DROP TABLE items',
        'COMMIT',
        'ROLLBACK',
        'BEGIN',
        'RELEASE sp1',
        'SAVEPOINT sp1',
        'EXEC sp_help',
        'EXECUTE stmt',
        'LOAD ext',
        'IMPORT tbl',
        'SELECT /* unclosed comment',
        "SELECT 'unclosed string",
        "SELECT 1 /*!50000 INTO OUTFILE '/tmp/x' */",
        "SELECT /* /* */ ' */ ; DROP TABLE items; -- '",
        "WITH a AS (SELECT $$'$$), b AS (DELETE FROM items RETURNING *) SELECT * FROM b",
        "SELECT $tag$hello$tag$",
        "SELECT 1 # ' \n DROP TABLE items -- '",
        "SELECT 'x\\' ' DROP TABLE items -- '",
        'PRAGMA optimize',
        "SELECT pg_read_file('/etc/passwd')",
        "SELECT dblink('host=evil', 'SELECT 1')",
        "SELECT set_config('search_path', 'public', false)",
      ]) {
        await expect(runtime.query({ sql: badSql })).rejects.toMatchObject({ code: -32003 });
      }
      expect(executed).toEqual([]);
      const ok: any = await runtime.query({ sql: 'SELECT 1' });
      expect(ok.rows).toEqual([[1]]);
    });

    it('blocks symlink named .env pointing to a safe file', async () => {
      const workspace = createWorkspace();
      cleanup = workspace.cleanup;
      const safeFile = path.join(workspace.dir, 'safe.ts');
      fs.writeFileSync(safeFile, 'export const ok = true;\n');
      fs.symlinkSync(safeFile, path.join(workspace.dir, '.env'));
      const runtime = new OumvRuntime({ workspaceDir: workspace.dir });
      try {
        runtime.getSource({ path: '.env' });
        expect.unreachable('expected SECURITY_VIOLATION');
      } catch (err: any) {
        expect(err.code).toBe(-32003);
        expect(String(err.message)).toMatch(/SECURITY_VIOLATION/);
      }
    });
  });

});

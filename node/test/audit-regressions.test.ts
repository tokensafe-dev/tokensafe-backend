import fs from 'node:fs';
import path from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';
import { OumvRuntime } from '../src/runtime.js';
import { createWorkspace, sha, EDIT_SOURCE } from './helpers/workspace.js';

const errorOf = async (fn: () => unknown): Promise<any> => {
  try {
    await fn();
  } catch (error) {
    return error;
  }
  return undefined;
};

describe('read-only SQL validation fails closed across dialects', () => {
  const executed: string[] = [];
  const runtime = new OumvRuntime({
    workspaceDir: process.cwd(),
    sandbox: {
      db: {
        query: async (sql: string) => {
          executed.push(sql);
          return { columns: [], rows: [] };
        },
      },
    } as any,
  });

  it.each([
    'SELECT 1; DROP TABLE t',
    'SELECT 1--1; DROP TABLE t', // MySQL: `--` without a space is arithmetic
    'SELECT "a\\"" ; DROP TABLE t -- "', // MySQL: backslash escapes in double quotes
    'SELECT 1 -- x\r; DROP TABLE t', // PostgreSQL: CR ends a line comment
    "SELECT 1 AS [']; DROP TABLE t; --']", // SQLite / SQL Server bracket identifiers
    "SELECT 1 AS [a]]']; DROP TABLE t; --'", // SQL Server: ]] is an escaped bracket
    'SELECT 1 AS [-- ]; DROP TABLE t', // comment marker inside a bracket identifier
    "SELECT $é$'$é$; DROP TABLE t --'", // PostgreSQL: non-ASCII dollar-quote tag
    'SELECT 1 /*M!50000 ; DROP TABLE t */', // MariaDB executable comment
    'SELECT "pg_read_file"(\'/etc/passwd\')', // quoted name hides the function
    'SELECT "set_config" /* x */ (\'a\',\'b\',true)',
  ])('refuses %j', async (sql) => {
    executed.length = 0;
    expect((await errorOf(() => runtime.query({ sql })))?.code).toBe(-32003);
    expect(executed).toEqual([]);
  });

  it.each([
    'SELECT 1;',
    "SELECT ';' AS x",
    "SELECT 'it''s; fine'",
    'SELECT "a;b" FROM t WHERE "b" IN (1)',
    "SELECT 1 -- it's a note; really\n",
    'SELECT 1 -- windows\r\n FROM t',
    'SELECT 1; -- done',
    '/* a; b */ SELECT 1',
    'SELECT 1 --\n',
    "SELECT ARRAY['a','b'][1]",
    "SELECT 'C:\\dir' AS p",
    'SELECT * FROM t WHERE id = $1',
    'WITH x AS (SELECT 1) SELECT * FROM x',
  ])('accepts %j', async (sql) => {
    executed.length = 0;
    expect(await errorOf(() => runtime.query({ sql }))).toBeUndefined();
    expect(executed).toHaveLength(1);
  });
});

describe('edit regressions', () => {
  let cleanup = () => {};
  afterEach(() => cleanup());
  const setup = (file: string, source: string) => {
    const workspace = createWorkspace();
    cleanup = workspace.cleanup;
    fs.writeFileSync(path.join(workspace.dir, file), source);
    return {
      runtime: new OumvRuntime({ workspaceDir: workspace.dir }),
      read: (name = file) => fs.readFileSync(path.join(workspace.dir, name), 'utf-8'),
    };
  };

  it('writes $ sequences of a patch replacement literally', async () => {
    const source = "const a = 'x';\n";
    const { runtime, read } = setup('dollar.js', source);
    await runtime.applyEdit({
      path: 'dollar.js',
      mode: 'patch',
      expectedVersion: sha(source),
      hunks: [{ target: "'x'", replacement: "'$$ $& $` $1'" }],
    });
    expect(read()).toBe("const a = '$$ $& $` $1';\n");
  });

  it('previews exactly the bytes apply writes', async () => {
    const source = 'export function one() {\n  return 1;\n}\nexport const two = 2;\n';
    for (const edit of [
      { mode: 'patch', hunks: [{ target: 'return 1;', replacement: 'return 11;' }] },
      { mode: 'symbol', symbol: 'one', replacement: 'export function one() {\n  return 11;\n}' },
      { mode: 'replace', replacement: 'export const two = 3;\n' },
    ]) {
      const { runtime, read } = setup('preview.js', source);
      const params = { path: 'preview.js', expectedVersion: sha(source), ...edit };
      const preview: any = runtime.previewEdit(params);
      expect(read()).toBe(source);
      const applied: any = await runtime.applyEdit(params);
      expect(preview.previews[0].newVersion, edit.mode).toBe(applied.newVersion);
      expect(preview.previews[0].newVersion).toBe(sha(read()));
      expect(preview.previews[0].unchanged).toBe(false);
      cleanup();
    }
  });

  it('refuses in preview what apply refuses, and reports no bytes for delete and rename', async () => {
    const source = 'export const two = 2;\n';
    const { runtime } = setup('preview.js', source);
    const base = { path: 'preview.js', expectedVersion: sha(source) };
    for (const edit of [
      { mode: 'patch', hunks: [] },
      { mode: 'patch', hunks: [{ target: 'absent', replacement: 'x' }] },
      { mode: 'patch', hunks: [{ target: '= 2;', replacement: '= (;' }] },
      { mode: 'symbol', symbol: 'absent', replacement: 'x' },
      { mode: 'rename' },
      { mode: 'rename', renameTo: 'edit_target.js' },
      { mode: 'delete', replacement: 'x' },
      { mode: 'replace' },
    ]) {
      const params = { ...base, ...edit };
      const applied = await errorOf(() => runtime.applyEdit(params));
      const previewed = await errorOf(() => runtime.previewEdit(params));
      expect(applied, JSON.stringify(edit)).toBeDefined();
      expect(previewed?.code, JSON.stringify(edit)).toBe(applied.code);
    }
    for (const edit of [{ mode: 'delete' }, { mode: 'rename', renameTo: 'moved.js' }]) {
      const preview: any = runtime.previewEdit({ ...base, ...edit });
      expect(preview.previews[0]).toMatchObject({ mode: edit.mode, wouldApply: true });
      expect(preview.previews[0].newVersion).toBeUndefined();
    }
  });

  it('refuses an apply that reuses the key of its preview', async () => {
    const { runtime, read } = setup('edit_target.js', EDIT_SOURCE);
    const params = {
      path: 'edit_target.js',
      replacement: 'export const value = 42;\n',
      expectedVersion: sha(EDIT_SOURCE),
      idempotencyKey: 'k1',
    };
    runtime.previewEdit(params);
    expect(await errorOf(() => runtime.applyEdit(params))).toMatchObject({
      code: -32001,
      data: { reason: 'idempotency_key_reused' },
    });
    expect(read()).toBe(EDIT_SOURCE);
    const applied: any = await runtime.applyEdit({ ...params, idempotencyKey: 'k2' });
    expect(applied.status).toBe('APPLIED');
  });

  it('runs concurrent requests with one idempotency key once', async () => {
    const { runtime, read } = setup('edit_target.js', EDIT_SOURCE);
    const params = {
      path: 'edit_target.js',
      replacement: 'export const value = 42;\n',
      expectedVersion: sha(EDIT_SOURCE),
      idempotencyKey: 'same',
    };
    const [first, second, other] = await Promise.allSettled([
      runtime.applyEdit(params),
      runtime.applyEdit(params),
      runtime.applyEdit({ ...params, replacement: 'export const value = 43;\n' }),
    ]);
    expect(first).toMatchObject({ status: 'fulfilled', value: { status: 'APPLIED' } });
    expect(second).toEqual(first);
    expect(other).toMatchObject({ status: 'rejected', reason: { data: { reason: 'idempotency_key_reused' } } });
    expect(read()).toBe(params.replacement);
  });

  it('does not replay a failed first attempt to a concurrent retry', async () => {
    const { runtime } = setup('edit_target.js', EDIT_SOURCE);
    const params = { path: 'edit_target.js', replacement: 'x;\n', expectedVersion: sha('other'), idempotencyKey: 'f' };
    const outcomes = await Promise.allSettled([runtime.applyEdit(params), runtime.applyEdit(params)]);
    expect(outcomes.map((o) => o.status)).toEqual(['rejected', 'rejected']);
    const applied: any = await runtime.applyEdit({ ...params, expectedVersion: sha(EDIT_SOURCE) });
    expect(applied.status).toBe('APPLIED');
  });
});

describe('verify assertions', () => {
  const create = (sandbox?: any) => {
    const runtime = new OumvRuntime({ workspaceDir: process.cwd(), sandbox });
    runtime.setHandler((_req, res) => {
      res.setHeader('content-type', 'application/json');
      res.end('{"total":1}');
    });
    return runtime;
  };
  const wrong = { fields: { total: 2 } };

  it('evaluates expect on every step and at the top level', async () => {
    const runtime = create();
    try {
      const steps: any = await runtime.verify({
        steps: [{ target: 'GET /a', expect: wrong }, { target: 'GET /b', expect: { fields: { total: 1 } } }],
      });
      expect(steps.status).toBe('failed');
      expect(steps.steps.map((s: any) => s.assertionStatus)).toEqual(['failed', 'passed']);
      expect(steps.steps[0].assertionMismatches).toHaveLength(1);
      expect(steps.steps[0].transportStatus).toBe('passed');
      expect(steps.transportStatus).toBe('passed');
      expect(steps.assertionStatus).toBe('failed');
    } finally {
      await runtime.dispose();
    }
  });

  it('evaluates expect inside a rollback or ephemeral sandbox', async () => {
    const runtime = create({
      db: {
        run: async (fn: () => Promise<unknown>) => ({ result: await fn(), rolledBack: true }),
        runEphemeral: async (fn: () => Promise<unknown>) => ({ result: await fn() }),
      },
    });
    try {
      for (const mode of ['rollback', 'ephemeral']) {
        const result: any = await runtime.verify({ target: 'GET /a', sandbox: { mode }, expect: wrong });
        expect(result.status, mode).toBe('failed');
        expect(result.assertionStatus, mode).toBe('failed');
      }
    } finally {
      await runtime.dispose();
    }
  });

  it('does not call an assertion it cannot run passed', async () => {
    const runtime = create();
    try {
      const result: any = await runtime.verify({
        target: 'GET /a',
        expect: { statusCode: 200, sqlInvariants: [{ query: 'SELECT 1', expected: 1 }] },
      });
      expect(result.assertionStatus).toBe('not_checked');
      expect(result.status).toBe('passed');
    } finally {
      await runtime.dispose();
    }
  });
});

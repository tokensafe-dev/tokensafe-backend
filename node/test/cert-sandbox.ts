import { createRequire } from 'node:module';
import type { VerifySandboxHook } from '../src/runtime.js';

// Loaded through require so Vite/Vitest does not try to resolve `node:sqlite`
// as a bundle target (it is a runtime built-in, present since Node 22.5).
const { DatabaseSync } = createRequire(import.meta.url)('node:sqlite') as typeof import('node:sqlite');

/**
 * The certification app's database, for real.
 *
 * A sandbox claim is about the application's session: the probe writes, the
 * verifier observes, and a ROLLBACK must make the write invisible to the next
 * reader. A counter can assert none of that — the previous fixture bumped a
 * number and returned `rolledBack: true` unconditionally, so the only thing
 * proven was that the flag travelled. This hook owns an actual SQLite
 * transaction (`node:sqlite`, no dependency) and reports what it observed.
 */
export interface CertSandbox {
  hook: VerifySandboxHook;
  /** Runs the probe write inside the sandbox (or outside it, for the control case). */
  writeProbe: () => void;
  /** Rows visible to a fresh read: 0 after a rolled-back probe. */
  countProbe: () => number;
  /** Probe writes issued since the last reset (proves the probe really ran). */
  writes: () => number;
  reset: () => void;
}

export function createCertSandbox(): CertSandbox {
  const db = new DatabaseSync(':memory:');
  db.exec('CREATE TABLE cert_probe (id INTEGER PRIMARY KEY AUTOINCREMENT, v INTEGER NOT NULL)');
  let probeWrites = 0;

  const writeProbe = () => {
    probeWrites += 1;
    db.prepare('INSERT INTO cert_probe (v) VALUES (1)').run();
  };

  const countProbe = () => {
    const row = db.prepare('SELECT COUNT(*) AS c FROM cert_probe').get() as { c: number } | undefined;
    return Number(row?.c ?? 0);
  };

  const reset = () => {
    db.exec('DELETE FROM cert_probe');
    probeWrites = 0;
  };

  const hook: VerifySandboxHook = {
    run: async <T>(fn: () => Promise<T> | T) => {
      db.exec('BEGIN');
      let result: T;
      try {
        result = await fn();
      } catch (error) {
        try {
          db.exec('ROLLBACK');
        } catch {
          /* already closed by the failing request */
        }
        throw error;
      }
      // `ROLLBACK` throwing means the transaction was already gone (the request
      // committed or rolled back on its own) — that is not a verified rollback.
      try {
        db.exec('ROLLBACK');
      } catch (error) {
        return {
          result,
          rolledBack: false,
          queries: 1,
          error: error instanceof Error ? error.message : String(error),
        } as never;
      }
      return { result, rolledBack: true, queries: 1 };
    },
    query: async (sql: string, _params?: unknown[], _limit?: number) => {
      if (/^\s*select\s+1\s*;?\s*$/i.test(sql)) {
        return { columns: ['value'], rows: [[1]] };
      }
      throw new Error('no such table: the certification database only answers SELECT 1');
    },
  };

  return { hook, writeProbe, countProbe, writes: () => probeWrites, reset };
}

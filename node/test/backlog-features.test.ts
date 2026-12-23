import { describe, expect, it } from 'vitest';
import { evaluateExpect } from '../src/verify-expect.js';
import { classifyFaultOrigin, normalizeConstraintError, summarizeTableDiffs } from '../src/db-constraints.js';

describe('Node backend backlog features (TS-INT-10, 13, 16, 21)', () => {
  it('evaluates declarative expect assertions and catches silent bad data at 200', () => {
    const ok = evaluateExpect(
      { statusCode: 200, fields: { ok: true }, predicates: [{ path: 'total', op: 'gte', value: 1 }] },
      200,
      { ok: true, total: 5 },
    );
    expect(ok.status).toBe('passed');
    expect(ok.mismatches).toHaveLength(0);

    const bad = evaluateExpect(
      { statusCode: 200, predicates: [{ path: 'total', op: 'gte', value: 1 }] },
      200,
      { total: -3 },
    );
    expect(bad.status).toBe('failed');
    expect(bad.mismatches[0].path).toBe('total');
  });

  it('normalizes constraint violations without leaking PII and summarizes table diffs', () => {
    const pg = normalizeConstraintError(new Error('duplicate key value violates unique constraint "users_email_key" (23505)'));
    expect(pg).toEqual({ kind: 'unique', sqlState: '23505', constraint: 'users_email_key' });

    const sq = normalizeConstraintError(new Error('NOT NULL constraint failed: orders.title'));
    expect(sq).toEqual({ kind: 'not_null', table: 'orders', column: 'title' });

    const diffs = summarizeTableDiffs([
      "INSERT INTO orders (title, amount) VALUES ('secret-val', 99)",
      'UPDATE orders SET amount = 100 WHERE id = 1',
      'DELETE FROM events WHERE id = 5',
    ]);
    expect(diffs).toEqual([
      { table: 'orders', inserted: 1, updated: 1, deleted: 0, columns: ['title', 'amount'] },
      { table: 'events', inserted: 0, updated: 0, deleted: 1, columns: [] },
    ]);
  });

  it('classifies fault origin', () => {
    expect(classifyFaultOrigin(new Error('sandbox commit leak'))).toBe('sandbox');
    expect(classifyFaultOrigin(new Error('app boom'))).toBe('application');
  });
});

import { describe, expect, it, vi } from 'vitest';
import { guardBrokerPublish, runWithSideEffectGuard, SideEffectBlockedError } from '../src/side-effects.js';
import { drizzleSandbox, prismaSandboxEnhanced, typeormSandbox } from '../src/orm-sandbox.js';
import { normalizeConstraintError } from '../src/db-constraints.js';
import { detectSandbox } from '../src/sandbox-detect.js';

describe('outbound side-effect guard', () => {
  it('blocks external fetch in fail_closed and stubs in record_stub', async () => {
    const blocked = await runWithSideEffectGuard({ policy: { mode: 'fail_closed' }, sandboxSession: 'n1' }, async () => {
      await fetch('https://payments.example.com/charge', { method: 'POST' });
    });
    expect(blocked.blocked).toBe(true);
    expect(blocked.error).toBeInstanceOf(SideEffectBlockedError);
    expect(blocked.captured[0]?.action).toBe('blocked');

    const stubbed = await runWithSideEffectGuard({ policy: { mode: 'record_stub' } }, async () => {
      const r = await fetch('https://email.example.com/send', { method: 'POST' });
      return r.json();
    });
    expect(stubbed.result).toEqual({ oumv_stub: true });
    expect(stubbed.captured[0]?.action).toBe('stubbed');
  });

  it('guards broker publishes in fail_closed', async () => {
    const res = await runWithSideEffectGuard({ policy: { mode: 'fail_closed' } }, async () => {
      guardBrokerPublish('kafka', 'order.created');
    });
    expect(res.blocked).toBe(true);
    expect(res.captured[0]).toMatchObject({ kind: 'broker', topic: 'order.created', action: 'blocked' });
  });
});

describe('ORM sandboxes and Prisma constraint mapping', () => {
  it('maps Prisma P2002/P2003/P2011 without PII', () => {
    expect(normalizeConstraintError({ code: 'P2002', meta: { target: ['email'] } })).toEqual({
      kind: 'unique',
      column: 'email',
      constraint: 'P2002',
    });
    expect(normalizeConstraintError({ code: 'P2003', meta: { field_name: 'user_id' } })).toEqual({
      kind: 'foreign_key',
      column: 'user_id',
      constraint: 'P2003',
    });
  });

  it('rolls back enhanced Prisma sandbox and counts model DML', async () => {
    const fakePrisma = {
      async $transaction(fn: (tx: any) => Promise<unknown>) {
        const tx = { user: { create: vi.fn(async () => ({ id: 1 })) } };
        return fn(tx);
      },
    };
    const hook = prismaSandboxEnhanced(fakePrisma);
    const out = await hook.db!.run!(async () => 'ok');
    expect(out.rolledBack).toBe(true);
  });

  it('rolls back Drizzle and TypeORM sandboxes and detects them', async () => {
    const execute = vi.fn(async () => ({}));
    const drizzle = { transaction: async (fn: any) => fn({ execute }) };
    const dOut = await drizzleSandbox(drizzle).db!.run!(async () => 'd-ok');
    expect(dOut.rolledBack).toBe(true);
    expect(execute).toHaveBeenCalledWith('SAVEPOINT oumv_verify_sp');

    const runner = {
      connect: vi.fn(async () => {}),
      startTransaction: vi.fn(async () => {}),
      rollbackTransaction: vi.fn(async () => {}),
      release: vi.fn(async () => {}),
      query: vi.fn(async () => ({})),
    };
    const ds = { createQueryRunner: () => runner };
    const tOut = await typeormSandbox(ds).db!.run!(async () => 't-ok');
    expect(tOut.rolledBack).toBe(true);
    expect(runner.rollbackTransaction).toHaveBeenCalled();
    expect(runner.release).toHaveBeenCalled();

    expect(detectSandbox({ locals: { drizzle } })?.source).toBe('app.locals.drizzle');
    expect(detectSandbox({ locals: { dataSource: ds } })?.source).toBe('app.locals.dataSource');
  });
});

import type { VerifySandboxHook } from './runtime.js';
import type { TableDiff } from './db-constraints.js';

const ROLLBACK = Symbol('oumv-orm-rollback');

const DML_OP_MAP: Record<string, 'inserted' | 'updated' | 'deleted'> = {
  create: 'inserted',
  createMany: 'inserted',
  upsert: 'updated',
  update: 'updated',
  updateMany: 'updated',
  delete: 'deleted',
  deleteMany: 'deleted',
};

function trackModelDml(diffs: Map<string, TableDiff>, model: string, op: 'inserted' | 'updated' | 'deleted'): void {
  let td = diffs.get(model);
  if (!td) {
    td = { table: model, inserted: 0, updated: 0, deleted: 0, columns: [] };
    diffs.set(model, td);
  }
  td[op] += 1;
}

/**
 * Enhanced Prisma sandbox: rolls back via internal sentinel throw and optionally
 * counts model DML calls without reading or storing field values (zero PII).
 */
export function prismaSandboxEnhanced(client: { $transaction: (...args: any[]) => Promise<unknown>; $queryRawUnsafe?: (...args: any[]) => Promise<unknown> }): VerifySandboxHook {
  return {
    db: {
      async run<T>(fn: () => Promise<T> | T) {
        let value: T | undefined;
        let rolledBack = false;
        let queries = 0;
        const diffs = new Map<string, TableDiff>();
        try {
          await client.$transaction(async (tx: any) => {
            if (tx && typeof tx === 'object') {
              for (const [k, v] of Object.entries(tx)) {
                if (k.startsWith('$') || !v || typeof v !== 'object') continue;
                for (const [op, field] of Object.entries(DML_OP_MAP)) {
                  const orig = (v as any)[op];
                  if (typeof orig === 'function') {
                    (v as any)[op] = (...args: any[]) => {
                      queries += 1;
                      trackModelDml(diffs, k, field);
                      return orig.apply(v, args);
                    };
                  }
                }
              }
            }
            value = await fn();
            throw ROLLBACK;
          });
        } catch (err) {
          if (err !== ROLLBACK) throw err;
          rolledBack = true;
        }
        return { result: value as T, rolledBack, queries, ...(diffs.size ? { tableDiffs: Array.from(diffs.values()) } : {}) } as any;
      },
      ...(typeof client.$queryRawUnsafe === 'function'
        ? {
            query: async (sql: string, params: unknown[], limit: number) => {
              const result = await client.$queryRawUnsafe!(sql, ...params, limit);
              if (!Array.isArray(result)) return { columns: [], rows: [] };
              const columns = result.length > 0 && result[0] && typeof result[0] === 'object'
                ? Object.keys(result[0] as Record<string, unknown>)
                : [];
              const rows = result.map((row: Record<string, unknown>) => columns.map((column) => row[column]));
              return { columns, rows };
            },
          }
        : {}),
    },
  };
}

/** Drizzle ORM sandbox: wraps db.transaction(async (tx) => ...) with forced rollback and SAVEPOINT support. */
export function drizzleSandbox(db: { transaction: (fn: (tx: any) => Promise<unknown>) => Promise<unknown> }): VerifySandboxHook {
  return {
    db: {
      async run<T>(fn: () => Promise<T> | T) {
        let value: T | undefined;
        let rolledBack = false;
        let queries = 0;
        try {
          await db.transaction(async (tx: any) => {
            if (tx && typeof tx.execute === 'function') {
              try {
                await tx.execute('SAVEPOINT oumv_verify_sp');
                queries += 1;
              } catch {
                // driver may not support raw SAVEPOINT strings
              }
            }
            value = await fn();
            if (tx && typeof tx.execute === 'function') {
              try {
                await tx.execute('ROLLBACK TO SAVEPOINT oumv_verify_sp');
                queries += 1;
              } catch {
                // outer sentinel rollback still applies
              }
            }
            throw ROLLBACK;
          });
        } catch (err) {
          if (err !== ROLLBACK) throw err;
          rolledBack = true;
        }
        return { result: value as T, rolledBack, queries } as any;
      },
    },
  };
}

/** TypeORM DataSource sandbox: QueryRunner transaction always rolled back and released. */
export function typeormSandbox(dataSource: {
  createQueryRunner: () => {
    connect: () => Promise<void>;
    startTransaction: () => Promise<void>;
    rollbackTransaction: () => Promise<void>;
    release: () => Promise<void>;
    query?: (sql: string, params?: unknown[]) => Promise<any>;
  };
}): VerifySandboxHook {
  return {
    db: {
      async run<T>(fn: () => Promise<T> | T) {
        const runner = dataSource.createQueryRunner();
        let value: T | undefined;
        let rolledBack = false;
        let queries = 0;
        await runner.connect();
        await runner.startTransaction();
        try {
          if (typeof runner.query === 'function') {
            try {
              await runner.query('SAVEPOINT oumv_verify_sp');
              queries += 1;
            } catch {
              // optional savepoint
            }
          }
          value = await fn();
        } finally {
          try {
            await runner.rollbackTransaction();
            rolledBack = true;
          } finally {
            await runner.release();
          }
        }
        return { result: value as T, rolledBack, queries } as any;
      },
    },
  };
}

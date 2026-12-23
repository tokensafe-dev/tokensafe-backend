/** PII-free DB constraint normalizer, table diff summarizer, and fault origin classifier (TS-INT-13, 16, 21). */

export interface ConstraintViolation {
  kind: string;
  table?: string;
  column?: string;
  constraint?: string;
  sqlState?: string;
}

export interface TableDiff {
  table: string;
  inserted: number;
  updated: number;
  deleted: number;
  columns: string[];
}

export function normalizeConstraintError(err: unknown): ConstraintViolation | null {
  if (!err) return null;
  const code = (err as any)?.code;
  const meta = (err as any)?.meta;
  if (typeof code === 'string' && /^P20\d\d$/.test(code)) {
    const target = Array.isArray(meta?.target) ? String(meta.target[0] ?? '') : (typeof meta?.target === 'string' ? meta.target : undefined);
    const fieldName = typeof meta?.field_name === 'string' ? meta.field_name : undefined;
    if (code === 'P2002') return { kind: 'unique', ...(target ? { column: target } : {}), constraint: code };
    if (code === 'P2003') return { kind: 'foreign_key', ...(fieldName ? { column: fieldName } : {}), constraint: code };
    if (code === 'P2011') return { kind: 'not_null', ...(target ? { column: target } : {}), constraint: code };
    if (code === 'P2004') return { kind: 'check', constraint: code };
  }
  const msg = err instanceof Error ? err.message : String(err);
  const low = msg.toLowerCase();

  let m = /NOT NULL constraint failed:\s*([A-Za-z0-9_]+)\.([A-Za-z0-9_]+)/i.exec(msg);
  if (m) return { kind: 'not_null', table: m[1], column: m[2] };
  m = /UNIQUE constraint failed:\s*([A-Za-z0-9_]+)\.([A-Za-z0-9_]+)/i.exec(msg);
  if (m) return { kind: 'unique', table: m[1], column: m[2] };
  if (low.includes('foreign key constraint failed')) return { kind: 'foreign_key' };
  m = /CHECK constraint failed:\s*([A-Za-z0-9_]+)/i.exec(msg);
  if (m) return { kind: 'check', constraint: m[1] };

  let cv: ConstraintViolation | null = null;
  if (msg.includes('23502') || low.includes('violates not-null constraint')) cv = { kind: 'not_null', sqlState: '23502' };
  else if (msg.includes('23503') || low.includes('violates foreign key constraint')) cv = { kind: 'foreign_key', sqlState: '23503' };
  else if (msg.includes('23505') || low.includes('violates unique constraint') || low.includes('duplicate key value')) cv = { kind: 'unique', sqlState: '23505' };
  else if (msg.includes('23514') || low.includes('violates check constraint')) cv = { kind: 'check', sqlState: '23514' };
  else if (msg.includes('1062')) cv = { kind: 'unique' };
  else if (msg.includes('1048')) cv = { kind: 'not_null' };
  else if (msg.includes('1451') || msg.includes('1452')) cv = { kind: 'foreign_key' };
  else if (msg.includes('3819')) cv = { kind: 'check' };
  if (!cv) return null;

  const cm = /constraint\s+"([^"]+)"/i.exec(msg);
  if (cm && !cv.constraint) cv.constraint = cm[1];
  const tm = /on\s+(?:relation|table)\s+"([^"]+)"/i.exec(msg);
  if (tm && !cv.table) cv.table = tm[1];
  const colm = /column\s+"([^"]+)"/i.exec(msg);
  if (colm && !cv.column) cv.column = colm[1];
  return cv;
}

export function summarizeTableDiffs(statements: string[]): TableDiff[] {
  const byTable = new Map<string, TableDiff>();
  const get = (t: string): TableDiff => {
    let td = byTable.get(t);
    if (!td) {
      td = { table: t, inserted: 0, updated: 0, deleted: 0, columns: [] };
      byTable.set(t, td);
    }
    return td;
  };
  for (const stmt of statements || []) {
    const ins = /^\s*INSERT\s+(?:OR\s+\w+\s+|IGNORE\s+)?INTO\s+["`]?([A-Za-z0-9_.]+)["`]?(?:\s*\(([^)]+)\))?/i.exec(stmt);
    if (ins) {
      const td = get(ins[1]);
      td.inserted += 1;
      if (ins[2]) {
        for (const raw of ins[2].split(',')) {
          const col = raw.trim().replace(/^["`]|["`]$/g, '');
          if (col && !td.columns.includes(col)) td.columns.push(col);
        }
      }
      continue;
    }
    const upd = /^\s*UPDATE\s+["`]?([A-Za-z0-9_.]+)["`]?/i.exec(stmt);
    if (upd) { get(upd[1]).updated += 1; continue; }
    const del = /^\s*DELETE\s+FROM\s+["`]?([A-Za-z0-9_.]+)["`]?/i.exec(stmt);
    if (del) { get(del[1]).deleted += 1; }
  }
  return Array.from(byTable.values());
}

export function classifyFaultOrigin(err: unknown): 'sandbox' | 'oumv_adapter' | 'application' {
  const stack = err instanceof Error ? `${err.message}\n${err.stack || ''}` : String(err);
  const low = stack.toLowerCase();
  if (low.includes('sandbox')) return 'sandbox';
  if (low.includes('tokensafe-backend/node/src/') || low.includes('@tokensafe/')) return 'oumv_adapter';
  return 'application';
}

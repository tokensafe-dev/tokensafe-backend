/** Declarative assertion evaluator for Node/TS OUMV verify `expect` blocks (TS-INT-10). */

export interface VerifyAssertionMismatch {
  path: string;
  op: string;
  expected?: unknown;
  received?: unknown;
  message: string;
}

const MISSING = Symbol('missing');

function resolvePath(data: unknown, path: string): unknown {
  let p = String(path || '').trim();
  if (p.startsWith('$.')) p = p.slice(2);
  else if (p === '$') return data;
  let cur: any = data;
  const tokens = p.match(/[^.\[\]]+|\[\d+\]/g) || [];
  for (const tok of tokens) {
    if (tok.startsWith('[') && tok.endsWith(']')) {
      const idx = Number(tok.slice(1, -1));
      if (Array.isArray(cur) && idx >= 0 && idx < cur.length) cur = cur[idx];
      else return MISSING;
    } else if (cur && typeof cur === 'object' && tok in cur) {
      cur = cur[tok];
    } else {
      return MISSING;
    }
  }
  return cur;
}

function evalPredicate(actual: unknown, op: string, expected: unknown): boolean {
  if (op === 'exists') return (actual !== MISSING) === (expected === undefined ? true : Boolean(expected));
  if (actual === MISSING) return op === 'neq';
  if (op === 'eq') return JSON.stringify(actual) === JSON.stringify(expected);
  if (op === 'neq') return JSON.stringify(actual) !== JSON.stringify(expected);
  if (op === 'contains') {
    if (typeof actual === 'string' && typeof expected === 'string') return actual.includes(expected);
    if (Array.isArray(actual)) return actual.includes(expected);
    return false;
  }
  if (op === 'in') return Array.isArray(expected) && expected.includes(actual);
  if (op === 'regex') {
    try { return new RegExp(String(expected)).test(String(actual)); } catch { return false; }
  }
  if (op === 'gt' || op === 'gte' || op === 'lt' || op === 'lte') {
    if (typeof actual !== 'number' || typeof expected !== 'number') return false;
    return op === 'gt' ? actual > expected : op === 'gte' ? actual >= expected : op === 'lt' ? actual < expected : actual <= expected;
  }
  if (op === 'type') {
    const t = String(expected).toLowerCase();
    if (t === 'null') return actual === null;
    if (t === 'array') return Array.isArray(actual);
    if (t === 'integer') return typeof actual === 'number' && Number.isInteger(actual);
    return typeof actual === t;
  }
  return false;
}

export function evaluateExpect(
  expect: Record<string, any> | undefined,
  statusCode?: number,
  body?: unknown,
  state?: Record<string, unknown>,
): { status: 'passed' | 'failed' | 'not_checked'; mismatches: VerifyAssertionMismatch[] } {
  if (!expect || typeof expect !== 'object' || Object.keys(expect).length === 0) {
    return { status: 'not_checked', mismatches: [] };
  }
  const mismatches: VerifyAssertionMismatch[] = [];
  if (expect.statusCode !== undefined) {
    const allowed = Array.isArray(expect.statusCode) ? expect.statusCode : [expect.statusCode];
    if (!allowed.includes(statusCode)) {
      mismatches.push({ path: 'statusCode', op: Array.isArray(expect.statusCode) ? 'in' : 'eq', expected: expect.statusCode, received: statusCode, message: `Expected statusCode ${JSON.stringify(expect.statusCode)}, received ${statusCode}` });
    }
  }
  if (expect.fields && typeof expect.fields === 'object') {
    for (const [k, v] of Object.entries(expect.fields)) {
      const actual = resolvePath(body, k);
      if (actual === MISSING || JSON.stringify(actual) !== JSON.stringify(v)) {
        mismatches.push({ path: k, op: 'eq', expected: v, received: actual === MISSING ? undefined : actual, message: `Expected ${k} == ${JSON.stringify(v)}` });
      }
    }
  }
  if (Array.isArray(expect.predicates)) {
    for (const pred of expect.predicates) {
      const actual = resolvePath(body, String(pred.path || ''));
      if (!evalPredicate(actual, String(pred.op || 'eq'), pred.value)) {
        mismatches.push({ path: String(pred.path || ''), op: String(pred.op || 'eq'), expected: pred.value, received: actual === MISSING ? undefined : actual, message: `Predicate failed: ${pred.path} ${pred.op}` });
      }
    }
  }
  if (expect.state && typeof expect.state === 'object') {
    for (const [k, v] of Object.entries(expect.state)) {
      const actual = resolvePath(state || {}, k);
      if (actual === MISSING || JSON.stringify(actual) !== JSON.stringify(v)) {
        mismatches.push({ path: `state.${k}`, op: 'eq', expected: v, received: actual === MISSING ? undefined : actual, message: `Expected state.${k} == ${JSON.stringify(v)}` });
      }
    }
  }
  if (mismatches.length > 0) return { status: 'failed', mismatches };
  // This runtime does not execute sqlInvariants; an assertion nobody ran is not a pass.
  const unchecked = Array.isArray(expect.sqlInvariants) && expect.sqlInvariants.length > 0;
  return { status: unchecked ? 'not_checked' : 'passed', mismatches };
}

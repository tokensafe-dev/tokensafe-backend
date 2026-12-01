import { timingSafeEqual } from 'node:crypto';

/**
 * Constant-time string comparison for session tokens. Length is leaked (as with
 * every timing-safe primitive); equal-length inputs are compared without an
 * early return, and a length mismatch still performs one comparison so the
 * rejection path costs the same as a wrong same-length token.
 */
export function tokensEqual(a: string, b: string): boolean {
  const left = Buffer.from(a, 'utf8');
  const right = Buffer.from(b, 'utf8');
  if (left.length !== right.length) {
    timingSafeEqual(left, left);
    return false;
  }
  return timingSafeEqual(left, right);
}

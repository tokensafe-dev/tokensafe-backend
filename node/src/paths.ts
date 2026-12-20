import {
  PathJailError,
  isSensitivePath as coreIsSensitivePath,
  resolveWorkspacePath as coreResolveWorkspacePath,
  splitSourceTarget,
} from 'tokensafe-oumv/runtime-core';
import { invalidParams, securityViolation } from './errors.js';

export { splitSourceTarget };

export function isSensitivePath(filePath: string): boolean {
  return coreIsSensitivePath(filePath) !== null;
}

export function resolveWorkspacePath(inputPath: string, workspaceDir: string): string {
  const raw = String(inputPath ?? '').trim();
  if (!raw) {
    throw invalidParams('INVALID_PARAMS: path is required');
  }
  try {
    return coreResolveWorkspacePath(inputPath, workspaceDir);
  } catch (err: any) {
    if (err instanceof PathJailError) {
      if (err.code === -32602) {
        throw invalidParams(err.message);
      }
      throw securityViolation(err.message, { reason: err.reason });
    }
    throw securityViolation(String(err?.message ?? err), { reason: 'path_traversal' });
  }
}

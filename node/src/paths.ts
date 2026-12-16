import {
  PathJailError,
  resolveWorkspacePath as coreResolveWorkspacePath,
  splitSourceTarget,
} from 'tokensafe-oumv/runtime-core';
import { invalidParams, securityViolation } from './errors.js';

export { splitSourceTarget };

export function resolveWorkspacePath(inputPath: string, workspaceDir: string): string {
  try {
    return coreResolveWorkspacePath(inputPath, workspaceDir);
  } catch (err: any) {
    if (err instanceof PathJailError && err.code === -32602) {
      throw invalidParams(err.message);
    }
    throw securityViolation(String(err?.message ?? err));
  }
}

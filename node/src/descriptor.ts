import {
  clearWorkspaceRuntimeDescriptor,
  getGlobalRuntimeDescriptorPath,
  writeWorkspaceRuntimeDescriptor,
} from 'tokensafe-oumv/runtime-core';

/**
 * Workspace discovery registry (spec §9.2). One file per workspace, keyed by
 * profile, so a Vite frontend and this backend never overwrite each other.
 * Written 0600, outside the repository.
 */
export interface RuntimeDescriptor {
  type: 'backend';
  name: string;
  version: string;
  url: string;
  pid?: number;
  authToken?: string;
  sessionToken?: string;
  workspace?: string;
  capabilities: { observeLevels: string[]; transports: string[] };
  frontend?: { bridge: boolean; clientPath?: string };
  startedAt?: string;
}

export function descriptorPath(workspaceDir: string, home?: string): string {
  return getGlobalRuntimeDescriptorPath(workspaceDir, { fallbackHome: home });
}

export function writeDescriptor(workspaceDir: string, descriptor: RuntimeDescriptor, home?: string): string {
  return writeWorkspaceRuntimeDescriptor(
    workspaceDir,
    'backend',
    descriptor as unknown as Record<string, unknown>,
    { fallbackHome: home }
  );
}

/** Removes only this profile's entry; a frontend entry keeps the file alive. */
export function deleteDescriptor(workspaceDir: string, home?: string): void {
  clearWorkspaceRuntimeDescriptor(workspaceDir, 'backend', { fallbackHome: home });
}

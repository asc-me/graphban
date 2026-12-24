import type { ApiKey } from "@/lib/types";

/** When a key expires, or null for never. A timestamp without an offset (SQLite) is UTC. */
export function keyExpiry(k: Pick<ApiKey, "expires_at">): Date | null {
  if (!k.expires_at) return null;
  return new Date(/(Z|[+-]\d{2}:?\d{2})$/.test(k.expires_at) ? k.expires_at : `${k.expires_at}Z`);
}

export function isExpiredKey(k: Pick<ApiKey, "expires_at">): boolean {
  const at = keyExpiry(k);
  return at !== null && at.getTime() <= Date.now();
}

/** A key that can still authenticate. Revoked and expired keys are not working. */
export function isWorkingKey(k: Pick<ApiKey, "revoked" | "expires_at">): boolean {
  return !k.revoked && !isExpiredKey(k);
}

/**
 * Keys pinned to this project, plus global keys (`project_id` null — the row labelled
 * "All projects"). A key pinned to some other project does not reach this one.
 */
export function reachesProject(k: Pick<ApiKey, "project_id">, projectId: string): boolean {
  return k.project_id == null || k.project_id === projectId;
}

export function keysForProject<T extends Pick<ApiKey, "project_id">>(
  keys: readonly T[],
  projectId: string,
): T[] {
  return keys.filter((k) => reachesProject(k, projectId));
}

/** Working keys for this project and All projects. The Keys badge and the top bar both use this. */
export function countWorkingKeys(
  keys: readonly Pick<ApiKey, "revoked" | "expires_at" | "project_id">[],
  projectId: string,
): number {
  return keys.filter((k) => isWorkingKey(k) && reachesProject(k, projectId)).length;
}

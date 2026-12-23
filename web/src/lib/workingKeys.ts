import type { ApiKey } from "@/lib/types";

/** A key that can still authenticate. Revoked keys are not working. */
export function isWorkingKey(k: Pick<ApiKey, "revoked">): boolean {
  return !k.revoked;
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
  keys: readonly Pick<ApiKey, "revoked" | "project_id">[],
  projectId: string,
): number {
  return keys.filter((k) => isWorkingKey(k) && reachesProject(k, projectId)).length;
}

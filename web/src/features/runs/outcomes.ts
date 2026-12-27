/**
 * Every outcome a run can carry, as `backend/app/services/runs.py` names them (GRPH-2241).
 * `runs-outcomes-drift.test.ts` reads that module and fails when a backend outcome constant
 * has no entry here, so the Runs filter cannot fall behind the server again.
 */
export const RUN_OUTCOMES = [
  "running", "drained", "stalled", "reach_refused", "idle", "exited", "stopped", "expired",
  "ended, no exit recorded",
] as const;

/** The filter's options: every known outcome, plus any a listed run carries that is not known yet. */
export function outcomeOptions(listed: ReadonlyArray<string | null | undefined>): string[] {
  const out: string[] = [...RUN_OUTCOMES];
  for (const o of listed) if (o && !out.includes(o)) out.push(o);
  return out;
}

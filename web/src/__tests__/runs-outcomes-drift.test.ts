import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import { describe, expect, it } from "vitest";

import { RUN_OUTCOMES } from "@/features/runs/outcomes";

/**
 * GRPH-2241: the Runs outcome filter fell behind the backend once (`idle`/`exited` shipped
 * with no option). Every module-level string constant in backend/app/services/runs.py must be
 * either a filter option or named here as not a run outcome, so a new backend outcome
 * constant fails this test until the filter offers it.
 */
const NOT_OUTCOMES = new Set([
  "NOT_RECORDED", "DEFAULT_WAVE", "UNSCOPED", "CALL_DETAIL_EXPIRED", "VERDICT_TOOLS", "CHECK_NAMES",
  "LIVE_STATUSES",
  // A review child's row outcome in a run's detail (GRPH-2242/2243), never a run's outcome:
  // the Runs filter filters runs, not the child rows inside one.
  "VERDICT_OUTCOMES", "NO_VERDICT",
]);

const src = readFileSync(resolve(__dirname, "../../../backend/app/services/runs.py"), "utf8");

function backendConstants(): Map<string, string[]> {
  const out = new Map<string, string[]>();
  for (const m of src.matchAll(/^([A-Z][A-Z0-9_]*)\s*=\s*(.+)$/gm)) {
    const values = [...m[2].matchAll(/"([^"]*)"/g)].map((v) => v[1]);
    if (values.length) out.set(m[1], values);
  }
  return out;
}

describe("Runs outcome filter vs backend run outcomes", () => {
  it("finds the backend outcome constants it guards", () => {
    const names = [...backendConstants().keys()];
    expect(names).toEqual(expect.arrayContaining(["IDLE", "EXITED", "RUNNING", "CLOSING_OUTCOMES", "ENDED_NO_EXIT"]));
  });

  it("offers every backend run outcome constant as a filter option", () => {
    const missing: string[] = [];
    for (const [name, values] of backendConstants()) {
      if (NOT_OUTCOMES.has(name)) continue;
      for (const v of values) if (!(RUN_OUTCOMES as readonly string[]).includes(v)) missing.push(`${name}=${v}`);
    }
    expect(missing).toEqual([]);
  });
});

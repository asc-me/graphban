import { describe, expect, it } from "vitest";

import { summarizeMeta } from "./model";

/** A sign-off's `rules` stamp as GRPH-2386 records it: every rule in force, by level. */
function rulesStamp(): Record<string, string> {
  const rules: Record<string, string> = {};
  for (let i = 0; i < 40; i++) rules[`rule.enforced_${i}`] = "enforce";
  for (let i = 0; i < 5; i++) rules[`rule.observed_${i}`] = "observe";
  rules["review.not_own_work"] = "enforce";
  return rules;
}

describe("summarizeMeta — a sign-off's rules stamp (GRPH-2392)", () => {
  const meta = {
    status: "done",
    evidence: [{ kind: "test", detail: "pnpm test 12 pass" }],
    rules: rulesStamp(),
  };

  it("counts the rules by level instead of listing every rule id inline", () => {
    const summary = summarizeMeta(meta);
    expect(summary).toBe(
      "status: done · evidence: test — pnpm test 12 pass · " +
        "rules: 46 rules in force (41 enforce, 5 observe); rule ids not shown here",
    );
    expect(summary).not.toMatch(/review\.not_own_work/);
    expect(summary).not.toMatch(/rule\.enforced_/);
    expect(summary.length).toBeLessThan(200);
  });

  it("says when no rules were in force, and spells one rule in the singular", () => {
    expect(summarizeMeta({ rules: {} })).toBe("rules: no rules in force");
    expect(summarizeMeta({ rules: { "review.not_own_work": "observe" } })).toBe(
      "rules: 1 rule in force (1 observe); rule ids not shown here",
    );
  });

  it("falls back to the generic rendering for a `rules` value that is not a stamp", () => {
    expect(summarizeMeta({ rules: "none" })).toBe("rules: none");
    expect(summarizeMeta({ rules: { a: { level: "enforce" } } })).toBe("rules: a: level: enforce");
  });
});

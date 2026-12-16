import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

/**
 * GHSA-rfgr-cjwv-66j6 (CVE-2026-137201): semver >=6.0.0 <6.3.2 has a ReDoS in
 * range parsing. @babel/core and @babel/helper-compilation-targets still
 * declare 6.3.1, so a pnpm override pins 6.3.2 — the patched release on the
 * 6.x line Babel asked for. A range of >=6.3.2 resolves to semver 7, which
 * this pin does not do.
 * Sabotage: put the override or a lockfile semver entry back on 6.3.1.
 */

const webRoot = join(dirname(fileURLToPath(import.meta.url)), "../..");

function atLeast(version: string, floor: string): boolean {
  const parts = (value: string) => value.split(".").map((part) => Number(part));
  const left = parts(version);
  const right = parts(floor);
  for (let i = 0; i < 3; i++) {
    const delta = (left[i] ?? 0) - (right[i] ?? 0);
    if (delta !== 0) return delta > 0;
  }
  return true;
}

describe("semver floor (GHSA-rfgr-cjwv-66j6)", () => {
  it("pins semver at the patched 6.3.2 release", () => {
    const pkg = JSON.parse(readFileSync(join(webRoot, "package.json"), "utf8")) as {
      pnpm?: { overrides?: { semver?: string } };
    };
    const override = (pkg.pnpm?.overrides?.semver ?? "").replace(/^[^\d]*/, "");
    expect(override, "semver override missing from package.json").not.toBe("");
    expect(atLeast(override, "6.3.2")).toBe(true);
    expect(override.startsWith("6.")).toBe(true);

    const lock = readFileSync(join(webRoot, "pnpm-lock.yaml"), "utf8");
    const published = [...lock.matchAll(/^ {2}semver@(\d+\.\d+\.\d+):/gm)].map((match) => match[1]!);
    expect(published.length, "semver missing from the lockfile").toBeGreaterThan(0);
    for (const version of published) expect(atLeast(version, "6.3.2")).toBe(true);

    const pins = [...lock.matchAll(/\n {6}semver: (\d+\.\d+\.\d+)/g)].map((match) => match[1]!);
    expect(pins.length, "semver pin missing from the lockfile").toBeGreaterThan(0);
    for (const version of pins) expect(atLeast(version, "6.3.2")).toBe(true);
  });
});

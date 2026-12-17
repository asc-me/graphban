import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

/**
 * GHSA-p4f5-76q4-ffq7 (CVE-2026-140097): vite >=4.0.0 <6.4.6 lets a
 * network-exposed dev server run code from a request URL. The direct
 * dependency stays on the 6.x line; 6.4.6 is the patched release. The
 * advisory is not added to ignoreGhsas.
 * Sabotage: put a lockfile vite entry back on 6.4.5.
 */

const webRoot = join(dirname(fileURLToPath(import.meta.url)), "../..");
const VITE_GHSA = "GHSA-p4f5-76q4-ffq7";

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

describe("vite floor (GHSA-p4f5-76q4-ffq7)", () => {
  it("pins vite at the patched 6.4.6 release", () => {
    const pkg = JSON.parse(readFileSync(join(webRoot, "package.json"), "utf8")) as {
      devDependencies?: { vite?: string };
      pnpm?: { auditConfig?: { ignoreGhsas?: string[] } };
    };
    const spec = (pkg.devDependencies?.vite ?? "").replace(/^[^\d]*/, "");
    expect(spec, "vite devDependency missing from package.json").not.toBe("");
    expect(atLeast(spec, "6.4.6")).toBe(true);
    expect(spec.startsWith("6.")).toBe(true);
    expect(pkg.pnpm?.auditConfig?.ignoreGhsas ?? []).not.toContain(VITE_GHSA);

    const lock = readFileSync(join(webRoot, "pnpm-lock.yaml"), "utf8");
    const published = [...lock.matchAll(/^ {2}vite@(\d+\.\d+\.\d+):/gm)].map((match) => match[1]!);
    expect(published.length, "vite missing from the lockfile").toBeGreaterThan(0);
    for (const version of published) expect(atLeast(version, "6.4.6")).toBe(true);

    const pins = [...lock.matchAll(/\n {6}vite: (\d+\.\d+\.\d+)/g)].map((match) => match[1]!);
    expect(pins.length, "vite pin missing from the lockfile").toBeGreaterThan(0);
    for (const version of pins) expect(atLeast(version, "6.4.6")).toBe(true);
  });
});

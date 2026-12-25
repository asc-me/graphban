import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

import { FACE_BY_VENDOR } from "@/lib/modelFamily";

import lookSrc from "../features/harness/look.ts?raw";

/**
 * PRD-144 "Kit tokens and motion": colour has three jobs. State colours are `st-*` tokens,
 * identity colours (faces) never equal a state, and the kit and the Harness look name
 * tokens rather than hard-coding hex.
 */

const CSS = readFileSync(join(dirname(fileURLToPath(import.meta.url)), "../index.css"), "utf8");

function themeTokens(css: string): Record<string, string> {
  const out: Record<string, string> = {};
  for (const m of css.matchAll(/--([a-z0-9_-]+):\s*([^;]+);/gi)) out[m[1]!] = m[2]!.trim();
  return out;
}
const TOKENS = themeTokens(CSS);

/** Follows `var(--x)` chains to the literal a token finally paints. */
function resolve(value: string, seen = new Set<string>()): string {
  const m = /^var\(--([a-z0-9_-]+)\)$/i.exec(value.trim());
  if (!m || seen.has(m[1]!)) return value.trim().toLowerCase();
  seen.add(m[1]!);
  return resolve(TOKENS[m[1]!] ?? "", seen);
}

const HEX = /#[0-9a-f]{3,8}\b/i;

/** Strips comments so a hex named in prose is not a literal the file paints with. */
const code = (src: string) => src.replace(/\/\*[\s\S]*?\*\//g, "").replace(/(^|[^:])\/\/.*$/gm, "$1");

export function hexLiterals(src: string): string[] {
  return code(src).match(new RegExp(HEX.source, "gi")) ?? [];
}

const KIT = import.meta.glob("../components/kit/**/*.{ts,tsx}", {
  query: "?raw",
  import: "default",
  eager: true,
}) as Record<string, string>;

describe("kit colours (PRD-144)", () => {
  it("no file under components/kit/ or features/harness/look.ts holds a hex colour literal", () => {
    const offenders: string[] = [];
    for (const [path, src] of [...Object.entries(KIT), ["features/harness/look.ts", lookSrc] as const]) {
      for (const hex of hexLiterals(src)) offenders.push(`${path}: ${hex}`);
    }
    expect(offenders).toEqual([]);
  });

  it("sabotage: the hex scan catches a literal and ignores one in a comment", () => {
    expect(hexLiterals('const c = "#6fe0c8";')).toEqual(["#6fe0c8"]);
    expect(hexLiterals("bg-[#f0b450]")).toEqual(["#f0b450"]);
    expect(hexLiterals("/* was #f0b450 */\nconst c = 1; // #fff")).toEqual([]);
  });

  const stateValues = () =>
    Object.entries(TOKENS)
      .filter(([k]) => k.startsWith("color-st-"))
      .map(([k, v]) => [k, resolve(v)] as const);

  const faceValues = () => [
    ...Object.entries(TOKENS)
      .filter(([k]) => k.startsWith("color-face-"))
      .map(([k, v]) => [k, resolve(v)] as const),
    ...Object.entries(FACE_BY_VENDOR).map(([vendor, v]) => [`face:${vendor}`, resolve(v)] as const),
  ];

  it("every default face resolves to a defined colour", () => {
    for (const [name, value] of Object.entries(FACE_BY_VENDOR)) {
      expect(resolve(value), name).toMatch(/^#[0-9a-f]{6}$/);
    }
  });

  it("no default face colour equals an st-* state token", () => {
    const states = stateValues();
    expect(states.length).toBeGreaterThanOrEqual(9);
    const clashes: string[] = [];
    for (const [face, fv] of faceValues()) {
      for (const [st, sv] of states) if (fv === sv) clashes.push(`${face} = ${st} (${sv})`);
    }
    expect(clashes).toEqual([]);
  });

  it("sabotage: the design's GPT face (st-unstick's hex) would be caught", () => {
    const unstick = resolve(TOKENS["color-st-unstick"]!);
    expect(unstick).toBe("#6fe0c8");
    expect(stateValues().some(([, v]) => v === "#6fe0c8")).toBe(true);
    expect(resolve(FACE_BY_VENDOR.OpenAI!)).not.toBe(unstick);
  });
});

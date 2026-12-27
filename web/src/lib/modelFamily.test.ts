import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

import { FACE_BY_VENDOR, VENDOR_BY_HARNESS, faceColor, modelFamily, modelVendor } from "./modelFamily";

/** The vendor spellings `canonical_vendor()` folds, read from the backend so a new one fails here. */
function canonicalVendors(): string[] {
  const src = readFileSync(
    join(dirname(fileURLToPath(import.meta.url)), "../../../backend/app/services/fleet.py"),
    "utf8",
  );
  const block = /_CANONICAL_VENDOR\s*=\s*\{([\s\S]*?)\n\}/.exec(src)?.[1] ?? "";
  return [...block.matchAll(/^\s*"([^"]+)"\s*:/gm)].map((m) => m[1]!);
}

describe("shared model family module (PRD-144)", () => {
  const vendors = canonicalVendors();

  it("reads canonical_vendor()'s list from the backend", () => {
    expect(vendors).toEqual(expect.arrayContaining(["claude", "anthropic", "grok", "xai", "codex", "openai"]));
    expect(vendors.length).toBeGreaterThanOrEqual(14);
  });

  it("names a family and a vendor for every vendor canonical_vendor() knows", () => {
    for (const v of vendors) {
      expect(VENDOR_BY_HARNESS[v], v).toBeTruthy();
      const fam = modelFamily(v, "");
      const maker = modelVendor(v, "");
      expect(fam, v).toBeTruthy();
      expect(fam, v).not.toBe("undeclared");
      expect(maker, v).toBe(VENDOR_BY_HARNESS[v]);
      expect(FACE_BY_VENDOR[maker], `${v} → ${maker} has a face`).toBeTruthy();
    }
  });

  it("an empty value is undeclared, not a company", () => {
    expect(modelFamily("", "")).toBe("undeclared");
    expect(modelVendor("", "")).toBe("undeclared");
    expect(modelVendor("undeclared", "")).toBe("undeclared");
    expect(modelVendor("  ", "")).toBe("undeclared");
    expect(faceColor("", "")).toBe("var(--color-face-undeclared)");
  });

  it("keeps the Harness derivations it moved from features/harness/look.ts", () => {
    expect(modelFamily("qwen-code", "qwen3-coder:30b")).toBe("qwen3");
    expect(modelFamily("claude", "sonnet-4.5")).toBe("sonnet");
    expect(modelFamily("claude", "claude-opus-5")).toBe("opus");
    expect(modelFamily("grok", "grok-4")).toBe("grok");
    expect(modelVendor("claude", "sonnet-4.5")).toBe("Anthropic");
    expect(modelVendor("codex", "gpt-5")).toBe("OpenAI");
    expect(modelVendor("grok-4.7", "")).toBe("xAI");
    expect(modelVendor("gemini-4-hydrogen-high", "")).toBe("Google");
    expect(modelVendor("cursor-agent", "composer-1")).toBe("Cursor");
    expect(faceColor("codex", "gpt-5")).toBe("var(--color-face-openai)");
  });

  it("an unknown harness keeps its own name as the vendor", () => {
    expect(modelVendor("newco", "")).toBe("newco");
  });
});

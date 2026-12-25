import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { ISSUE_COLOR } from "@/components/kit/AgentFace";
import { SHAPES } from "@/components/kit/shapes";
import { VENDOR_BY_HARNESS } from "@/lib/modelFamily";

import {
  BOT_THEME_KEY,
  defaultTheme,
  loadTheme,
  normalizeTheme,
  resetTheme,
  saveTheme,
  THEME_VENDORS,
  themedFace,
  themeShapes,
} from "./botTheme";

beforeEach(() => localStorage.clear());
afterEach(() => localStorage.clear());

describe("bot theme defaults", () => {
  it("draws Claude a square, GPT and Cursor a circle, Gemini a diamond, every other vendor a hex", () => {
    const t = loadTheme();
    expect(themedFace(t, "claude", "opus").shape).toBe("square");
    expect(themedFace(t, "codex", "gpt-5").shape).toBe("circle");
    expect(themedFace(t, "cursor-agent", "composer").shape).toBe("circle");
    expect(themedFace(t, "agy", "gemini-3").shape).toBe("diamond");
    for (const [v, m] of [
      ["grok", "grok-4"],
      ["qwen-code", "qwen3-coder"],
      ["dsh", "deepseek-v3"],
      ["gbagent", ""],
    ]) {
      expect(themedFace(t, v!, m!).shape).toBe("hex");
    }
  });

  it("has one entry per vendor behind canonical_vendor()", () => {
    expect(new Set(THEME_VENDORS)).toEqual(new Set(Object.values(VENDOR_BY_HARNESS)));
    const d = defaultTheme();
    for (const v of THEME_VENDORS) {
      expect(d.vendorShape[v]).toBeDefined();
      expect(d.vendorColor[v]).toBeDefined();
    }
  });

  it("keeps the undeclared mark for an agent that declared nothing", () => {
    expect(themedFace(defaultTheme(), "", "").shape).toBe("undeclared");
  });

  it("colours by issue type on a ticket and by model alone", () => {
    const d = defaultTheme();
    expect(themedFace(d, "claude", "opus", "bug").color).toBe(ISSUE_COLOR.bug);
    expect(themedFace(d, "claude", "opus").color).toBe("var(--color-face-anthropic)");
  });
});

describe("bot theme choices", () => {
  it("giving xai the star draws a star for xai and leaves alibaba a hex", () => {
    const d = defaultTheme();
    const t = { ...d, vendorShape: { ...d.vendorShape, xAI: "star" } };
    expect(themedFace(t, "grok", "grok-4").shape).toBe("star");
    expect(themedFace(t, "qwen-code", "qwen3-coder").shape).toBe("hex");
  });

  it("shape by issue type applies on a ticket only", () => {
    const t = { ...defaultTheme(), shapeBy: "issue" as const };
    expect(themedFace(t, "claude", "opus", "bug").shape).toBe("triangle");
    expect(themedFace(t, "claude", "opus").shape).toBe("square");
  });

  it("colour by model ignores the ticket's issue type", () => {
    const d = defaultTheme();
    const t = { ...d, colorBy: "model" as const, vendorColor: { ...d.vendorColor, Anthropic: "issue:feature" } };
    expect(themedFace(t, "claude", "opus", "bug").color).toBe(ISSUE_COLOR.feature);
  });
});

describe("bot theme storage", () => {
  it("survives a reload and Reset restores the defaults", () => {
    const d = defaultTheme();
    saveTheme({ ...d, vendorShape: { ...d.vendorShape, xAI: "star" } });
    expect(localStorage.getItem(BOT_THEME_KEY)).not.toBeNull();
    expect(loadTheme().vendorShape.xAI).toBe("star");
    resetTheme();
    expect(localStorage.getItem(BOT_THEME_KEY)).toBeNull();
    expect(loadTheme()).toEqual(defaultTheme());
  });

  it("falls back to the entry's default for a shape that left the registry", () => {
    localStorage.setItem(
      BOT_THEME_KEY,
      JSON.stringify({ vendorShape: { xAI: "octagon", Anthropic: "star" }, issueShape: { bug: "gone" } }),
    );
    const t = loadTheme();
    expect(t.vendorShape.xAI).toBe("hex");
    expect(t.vendorShape.Anthropic).toBe("star");
    expect(t.issueShape.bug).toBe("triangle");
    expect(themedFace(t, "grok", "grok-4").shape).toBe("hex");
  });

  it("reads garbage as the defaults", () => {
    localStorage.setItem(BOT_THEME_KEY, "{not json");
    expect(loadTheme()).toEqual(defaultTheme());
    expect(normalizeTheme({ shapeBy: "nonsense", vendorColor: { xAI: "#fff" } })).toEqual(defaultTheme());
  });

  it("offers every registry shape, read at call time", () => {
    expect(themeShapes()).toEqual(Object.keys(SHAPES));
  });
});

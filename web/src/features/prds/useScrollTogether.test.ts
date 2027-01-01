import { describe, expect, it } from "vitest";

import { headingLines, mapScroll } from "./useScrollTogether";

/** GRPH-3685: which lines are headings, and where a scroll on one side lands on the other. */
describe("headingLines", () => {
  it("finds headings by line and skips a ## inside a code block or a comment", () => {
    const text = ["# Title", "", "## A", "```", "## not one", "```", "<!--", "## hidden", "-->", "## B", "text"].join("\n");
    expect(headingLines(text)).toEqual([0, 2, 9]);
  });

  it("does not care what a heading says, so a changed heading still counts", () => {
    expect(headingLines("## Renamed just now\n\nbody")).toEqual([0]);
  });
});

describe("mapScroll", () => {
  it("follows the headings by order and interpolates between them", () => {
    expect(mapScroll([0, 100, 200], [0, 300, 400], 0)).toBe(0);
    expect(mapScroll([0, 100, 200], [0, 300, 400], 100)).toBe(300);
    expect(mapScroll([0, 100, 200], [0, 300, 400], 50)).toBe(150);
    expect(mapScroll([0, 100, 200], [0, 300, 400], 150)).toBe(350);
  });

  it("matches the same way whichever side moves", () => {
    expect(mapScroll([0, 300, 400], [0, 100, 200], 300)).toBe(100);
  });

  it("moves nothing past the last matched heading when the counts differ", () => {
    expect(mapScroll([0, 100], [0, 300, 500], 150)).toBeNull();
    expect(mapScroll([0, 100], [0, 300, 500], 50)).toBe(150);
  });

  it("moves nothing when a side has no headings", () => {
    expect(mapScroll([], [0, 10], 5)).toBeNull();
  });
});

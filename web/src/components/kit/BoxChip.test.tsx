import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { BoxChip, boxFreshness, DEFAULT_STALE_AFTER_MS } from "./BoxChip";

afterEach(() => cleanup());

const NOW = Date.parse("2026-12-24T12:00:00Z");

describe("boxFreshness", () => {
  it("is unknown with no sync time, whatever the clock", () => {
    expect(boxFreshness(null, { now: NOW })).toBe("unknown");
    expect(boxFreshness(undefined, { now: NOW })).toBe("unknown");
    expect(boxFreshness("", { now: NOW })).toBe("unknown");
    expect(boxFreshness("not a date", { now: NOW })).toBe("unknown");
  });

  it("is synced inside the window and stale past it", () => {
    expect(boxFreshness(NOW - 1000, { now: NOW })).toBe("synced");
    expect(boxFreshness(NOW - DEFAULT_STALE_AFTER_MS - 1, { now: NOW })).toBe("stale");
    expect(boxFreshness(NOW - 5000, { now: NOW, staleAfterMs: 1000 })).toBe("stale");
  });

  it("reads a zone-less timestamp as UTC", () => {
    expect(boxFreshness("2026-12-24T11:59:00", { now: NOW })).toBe("synced");
  });

  it("failing wins over a fresh sync and over no sync", () => {
    expect(boxFreshness(NOW, { now: NOW, failing: true })).toBe("failing");
    expect(boxFreshness(null, { now: NOW, failing: true })).toBe("failing");
  });
});

describe("BoxChip", () => {
  it("shows initials, box name and the freshness word", () => {
    render(<BoxChip initials="AC" box="ms-s1-ubt" syncedAt={NOW - 1000} now={NOW} />);
    const chip = screen.getByTestId("box-chip");
    expect(chip.textContent).toContain("AC");
    expect(chip.textContent).toContain("ms-s1-ubt");
    expect(screen.getByTestId("box-chip-freshness").textContent).toBe("Synced");
    expect(chip.className).toContain("text-st-done");
  });

  it("draws every state with its own word and colour", () => {
    const cases = [
      { props: { syncedAt: NOW - DEFAULT_STALE_AFTER_MS * 2 }, word: "Stale", tone: "text-st-review" },
      { props: { syncedAt: NOW, failing: true }, word: "Failing", tone: "text-st-blocked" },
      { props: { syncedAt: null }, word: "Freshness unknown", tone: "text-face-undeclared" },
    ];
    for (const c of cases) {
      render(<BoxChip initials="AC" box="b" now={NOW} {...c.props} />);
      expect(screen.getByTestId("box-chip-freshness").textContent).toBe(c.word);
      expect(screen.getByTestId("box-chip").className).toContain(c.tone);
      cleanup();
    }
  });

  it("renders a placeholder face for empty initials", () => {
    render(<BoxChip initials="" box="b" now={NOW} />);
    expect(screen.getByTestId("box-chip").textContent).toContain("?");
  });
});

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { requestAge } from "./RequestsView";

const NOW = new Date("2026-12-04T12:00:00Z");

describe("requestAge (GRPH-2211)", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(NOW);
  });
  afterEach(() => vi.useRealTimers());

  it("computes the age from created_at, not the stored ago string", () => {
    const twoDaysAgo = new Date(NOW.getTime() - 2 * 86400 * 1000).toISOString();
    expect(requestAge({ created_at: twoDaysAgo, ago: "just now" })).toBe("2d");
  });

  it("reads a zone-less SQLite timestamp as UTC", () => {
    expect(requestAge({ created_at: "2026-12-04T09:00:00", ago: "just now" })).toBe("3h");
  });

  it("falls back to the stored string only when there is no timestamp", () => {
    expect(requestAge({ created_at: "", ago: "6h ago" })).toBe("6h");
  });
});

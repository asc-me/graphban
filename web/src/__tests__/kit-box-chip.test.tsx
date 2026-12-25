import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { BoxChip } from "@/components/kit/BoxChip";

afterEach(() => cleanup());

// PRD-144 Kit components acceptance: unknown is never drawn as current.
describe("Box Chip acceptance (GRPH-2926)", () => {
  it("given no sync time renders 'Freshness unknown' and never the synced style", () => {
    render(<BoxChip initials="AC" box="ms-s1-ubt" />);
    const chip = screen.getByTestId("box-chip");
    expect(chip.getAttribute("data-freshness")).toBe("unknown");
    expect(screen.getByText("Freshness unknown")).toBeTruthy();
    expect(chip.textContent).not.toMatch(/\bSynced\b/);
    expect(chip.outerHTML).not.toContain("st-done");
  });
});

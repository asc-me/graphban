import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { EffortCurve } from "@/features/harness/EffortCurve";
import { PerformanceGrid } from "@/features/harness/PerformanceGrid";
import type { HarnessCell, HarnessReport } from "@/lib/types";

/** A served leaf: its stored key, and the group the server shows it under (GRPH-2088). */
const leaf = (vendor: string, model: string, group: string, finished: number, signed_off: number): HarnessCell => ({
  key: { vendor, model, binary_version: "1", capability: "A1", size_band: "M" },
  group: { vendor: group, model },
  finished,
  signed_off,
  bounced: 0,
  rate: signed_off / finished,
  below_floor: finished < 5,
  sampling: { first_choice: finished, fallback: 0, explicit: 0, unknown: 0, probe: 0 },
  kind: "leaf",
  family: "A",
  label: "A1",
  skew: null,
  median_seconds: null,
  cost: { comparable: false, reason: "none" } as never,
  versions_seen: [],
  is_current_version: true,
  series: [],
});

const fam = (l: HarnessCell): HarnessCell => ({
  ...l, kind: "family", label: "family rollup", key: { ...l.key, capability: "A" }, leaves: [l],
});

const data = {
  project_id: "core",
  window_days: 90,
  versions: "current",
  floor: 5,
  skew_share: 0.8,
  generated_at: "",
  below_floor_count: 0,
  cells: [
    fam(leaf("xai", "", "xai", 7, 3)),
    fam(leaf("xai", "grok-4.7", "xai", 10, 8)),
    fam(leaf("grok", "grok-4.7", "xai", 6, 5)),
    fam(leaf("anthropic", "opus", "anthropic", 9, 9)),
  ],
  capability_set: { leaves: ["A1"], families: { A: ["A1"] }, labels: { A1: "Localised fix" } },
} as unknown as HarnessReport;

describe("PerformanceGrid vendor groups (GRPH-2088)", () => {
  it("shows one xai group with its model row and one model-not-reported row beneath it", () => {
    render(<PerformanceGrid data={data} routing={[]} />);
    const groups = screen.getAllByTestId("harness-grid-group");
    expect(groups.map((g) => g.getAttribute("data-vendor"))).toEqual(["xai", "anthropic"]);
    expect(groups[0]).toHaveTextContent("23 runs");

    const rows = screen.getAllByTestId("harness-grid-row");
    const xaiRows = rows.filter((r) => r.getAttribute("data-vendor") === "xai");
    expect(xaiRows).toHaveLength(2);
    // grok:grok-4.7 and xai:grok-4.7 are one row, summed.
    expect(xaiRows[0]).toHaveTextContent("grok-4.7");
    expect(xaiRows[0]).toHaveTextContent("16 runs");
    expect(within(xaiRows[1]).getByTestId("harness-row-model-not-reported")).toHaveTextContent("model not reported");
    expect(xaiRows[1]).toHaveTextContent("7 runs");
    // No bare vendor row, and no `grok` anywhere as a vendor.
    expect(rows.filter((r) => r.getAttribute("data-vendor") === "grok")).toHaveLength(0);
    // The group header sits directly above its rows.
    const order = [...document.querySelectorAll("[data-testid='harness-grid-group'],[data-testid='harness-grid-row']")];
    expect(order.indexOf(groups[0]) + 1).toBe(order.indexOf(xaiRows[0]));
    expect(order.indexOf(xaiRows[0]) + 1).toBe(order.indexOf(xaiRows[1]));
  });

  it("draws one effort chart for the folded pair", () => {
    render(<EffortCurve cells={data.cells} floor={5} />);
    const names = screen.getAllByTestId("harness-effort-row").map((r) => r.querySelector("[title]")?.getAttribute("title"));
    expect(names).toEqual(["xai · model not reported", "xai:grok-4.7", "anthropic:opus"]);
  });
});

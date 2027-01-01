import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { EffortCurve } from "@/features/harness/EffortCurve";
import { PerformanceGrid } from "@/features/harness/PerformanceGrid";
import type { HarnessCell, HarnessReport, HarnessUnavailable } from "@/lib/types";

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
  it("shows protocol passes on E1 and ticket sign-offs on the family and work cells", () => {
    const work = leaf("xai", "grok", "xai", 10, 5);
    const e1: HarnessCell = {
      ...work,
      key: { ...work.key, capability: "E1" },
      family: "E",
      label: "E1",
      protocol_passed: 8,
      rate: 0.8,
      series: [{ week: "2026-W45", finished: 10, signed_off: 5, protocol_passed: 8,
        rate: 0.8, below_floor: false, median_seconds: null }],
    };
    const family = { ...fam(work), family: "E", key: { ...work.key, capability: "E" }, leaves: [e1] };
    render(<PerformanceGrid data={{ ...data, cells: [fam(work), family] }} routing={[]} />);
    expect(screen.getByTestId("harness-grid-row")).toHaveTextContent("10 runs");
    expect(screen.getByRole("button", { name: /E family rollup: 5 of 10 signed off/ })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Expand E into/ }));
    const protocol = screen.getByRole("button", { name: /E1: 8 of 10 passed protocol checks/ });
    expect(protocol).toHaveTextContent("80%");
    fireEvent.click(protocol);
    expect(screen.getByTestId("harness-panel-xy")).toHaveTextContent("8/10 passed protocol checks");
    expect(screen.getByTestId("harness-panel-bands")).toHaveTextContent("M 8/10");
    expect(screen.getByTitle("2026-W45: 8/10 passed protocol checks")).toBeInTheDocument();
  });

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

describe("PerformanceGrid not-installed notices (GRPH-2153)", () => {
  const caps = ["A1", "A4", "B1", "B2", "B3", "B4", "B5", "B7", "E3"];
  const unavailable: HarnessUnavailable[] = caps.map((capability, i) => ({
    vendor: "deepseek", model: "deepseek-flash", capability,
    reason: "not installed", label: "adapter 'dsh' needs 'dsh', which is not on PATH",
    control: "gbfleet doctor", drops: i + 1,
  }));
  const withUnavailable = { ...data, unavailable } as HarnessReport;

  it("collapses nine not-installed cells for one model into one notice naming 9 cells and the summed drops", () => {
    render(<PerformanceGrid data={withUnavailable} routing={[]} />);
    const notices = screen.getAllByTestId("harness-unavailable");
    expect(notices).toHaveLength(1);
    expect(notices[0]).toHaveTextContent("deepseek:deepseek-flash");
    expect(within(notices[0]).getByTestId("harness-unavailable-count")).toHaveTextContent(
      "(affects 9 cells, dropped 45 times)",
    );
    expect(within(notices[0]).getByTestId("harness-unavailable-cells")).toHaveTextContent(caps.join(", "));
    expect(notices[0]).toHaveTextContent("gbfleet doctor");
  });

  it("renders the performance grid before the notices", () => {
    render(<PerformanceGrid data={withUnavailable} routing={[]} />);
    const firstRow = screen.getAllByTestId("harness-grid-row")[0];
    const notice = screen.getByTestId("harness-unavailable");
    expect(firstRow.compareDocumentPosition(notice) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });
});

describe("PerformanceGrid removed models (GRPH-2282)", () => {
  const withRemoved = {
    ...data,
    removed_models: [{ vendor: "anthropic", model: "opus", listed_at: "2026-12-07T10:00:00+00:00" }],
  } as HarnessReport;

  it("hides a removed model by default and a control shows it, labelled, with its history", () => {
    render(<PerformanceGrid data={withRemoved} routing={[]} />);
    expect(screen.queryByText("opus")).toBeNull();
    const control = screen.getByTestId("harness-show-removed");
    expect(control).toHaveTextContent("Show 1 removed model");
    fireEvent.click(control);
    expect(screen.getByText("opus")).toBeTruthy();
    expect(screen.getByTestId("harness-row-removed")).toHaveTextContent("removed by its harness");
    expect(screen.getByTestId("harness-row-removed")).toHaveTextContent("2026-12-07");
    expect(screen.getAllByText("9 runs").length).toBeGreaterThan(0);
  });

  it("hides nothing and offers no control when no listing marks a model removed", () => {
    render(<PerformanceGrid data={data} routing={[]} />);
    expect(screen.getByText("opus")).toBeTruthy();
    expect(screen.queryByTestId("harness-show-removed")).toBeNull();
  });
});

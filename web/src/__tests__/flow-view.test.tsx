import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { FlowView } from "@/features/flow/FlowView";
import { ProjectProvider } from "@/features/ProjectContext";
import type { FlowComparison, FlowPage } from "@/lib/types";

const stages = (h: Partial<Record<string, number>>) => {
  const all = ["starting", "building", "waiting_for_review", "reviewing", "waiting_for_rework", "blocked", "waiting_to_merge"] as const;
  const total = all.reduce((s, k) => s + (h[k] ?? 0), 0);
  return { total_hours: total, stages: all.map((stage) => ({ stage, hours: h[stage] ?? 0, share: total ? (h[stage] ?? 0) / total : null })) };
};

function page(over: Partial<FlowPage> = {}): FlowPage {
  return {
    project_id: "core",
    filters: { prd: null, line: null, kind: null },
    start: "2026-12-18T00:00:00+00:00", end: "2026-12-25T00:00:00+00:00",
    coverage: { measured: true, measured_from: "2026-01-01T00:00:00+00:00", reason: null, start: "2026-12-18T00:00:00+00:00", end: null },
    headline: { items_merged: 3, median_hours: 6, p90_hours: 11, no_bounce_share: 0.667 },
    item_count: 3,
    total: { hours: 18 },
    stage_bar: stages({ building: 7, waiting_for_review: 1, reviewing: 2, waiting_for_rework: 6, waiting_to_merge: 2 }),
    ci: { measured: true, reason: null, runs: 1, not_measured: 0, mean_elapsed_seconds: 10800, mean_job_runner_wait_seconds: 3600, mean_job_running_seconds: 10800, overlaps: "review", label: "CI overlaps review: shown beside the stages, never added to the total", in_total: false },
    findings: null,
    findings_held: { reason: "Findings are held back: only 3 items were measured in this period, and findings are shown from 10 on.", min_items: 10, item_count: 3 },
    merge_wait_left_out: null,
    slowest: [
      { item: "GRPH-3", hours: 10, stages: { building: 2, waiting_for_rework: 6, waiting_to_merge: 2 } },
      { item: "GRPH-2", hours: 5, stages: { building: 3, reviewing: 2 } },
    ],
    merged: [],
    available_filters: { prds: ["GRPH-P1"], lines: [], kinds: ["feature", "fix", "performance", "chore"] },
    comparison: null,
    ...over,
  };
}

const comparison: FlowComparison = {
  mode: "previous", label: null, at: null,
  baseline: { start: "2026-12-11T00:00:00+00:00", end: "2026-12-18T00:00:00+00:00", coverage: { measured: true, measured_from: null, reason: null, start: "", end: null }, headline: { items_merged: 1, median_hours: 3, p90_hours: 3, no_bounce_share: 1 }, item_count: 1, total: { hours: 2 } },
  values: {
    items_merged: { current: 3, baseline: 1, difference: 2 },
    median_hours: { current: 6, baseline: 3, difference: 3 },
    p90_hours: { current: 11, baseline: null, difference: null },
    no_bounce_share: { current: 0.667, baseline: 1, difference: -0.333 },
    total_hours: { current: 18, baseline: 2, difference: 16 },
    item_count: { current: 3, baseline: 1, difference: 2 },
  },
};

const flowPage = vi.fn(async (..._a: unknown[]) => page());
const flowItem = vi.fn(async (..._a: unknown[]) => ({
  item: "GRPH-3",
  stage_bar: { stages: [{ stage: "building", started_at: "2026-12-20T01:00:00+00:00", ended_at: "2026-12-20T03:00:00+00:00", hours: 2, open: false, derived: false }], ready_to_merged_hours: 11, handout_to_merged_hours: 10, measured: true },
  ci: { overlaps: "review", label: "", in_total: false, measured: true, reason: null, runs: [{ measured: true, elapsed_seconds: 100, jobs: [] }] },
}));

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => [{ id: "core", name: "Core", tag: "GRPH" }]),
    flowPage: (...a: unknown[]) => flowPage(...a),
    flowItem: (...a: unknown[]) => flowItem(...a),
  },
}));

function show() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/flow"]}>
        <ProjectProvider>
          <FlowView />
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  flowPage.mockReset();
  flowPage.mockImplementation(async () => page());
  flowItem.mockClear();
});

describe("FlowView", () => {
  it("shows the headline, the stage bar, the CI panel, the findings and the slowest items", async () => {
    show();
    expect(await screen.findByTestId("flow-merged")).toHaveTextContent("3");
    expect(screen.getByTestId("flow-median")).toHaveTextContent("6.0 h");
    expect(screen.getByTestId("flow-p90")).toHaveTextContent("11.0 h");
    expect(screen.getByTestId("flow-no-bounce")).toHaveTextContent("67%");
    expect(screen.getByTestId("flow-stage-bar")).toHaveTextContent("Total 18.0 h");
    expect(screen.getByTestId("flow-stage-waiting_for_rework")).toHaveTextContent("6.0 h");
    // The bar draws only stages with time, and its widths add up to the whole bar.
    const widths = ["building", "waiting_for_review", "reviewing", "waiting_for_rework", "waiting_to_merge"]
      .map((s) => parseFloat((screen.getByTestId(`flow-bar-${s}`) as HTMLElement).style.width));
    expect(widths.reduce((a, b) => a + b, 0)).toBeCloseTo(100, 5);
    expect(screen.queryByTestId("flow-bar-blocked")).toBeNull();
    expect(screen.getByTestId("flow-ci-label")).toHaveTextContent("overlaps review");
    expect(screen.getByTestId("flow-ci-label")).toHaveTextContent("not added to the total");
    expect(screen.getByTestId("flow-findings-held")).toHaveTextContent("held back");
    const rows = within(screen.getByTestId("flow-slowest")).getAllByRole("button").map((b) => b.textContent);
    expect(rows).toEqual(["GRPH-3", "GRPH-2"]);
  });

  it("a period with nothing merged says so, and CI not measured is not a zero", async () => {
    flowPage.mockImplementation(async () => page({
      headline: { items_merged: 0, median_hours: null, p90_hours: null, no_bounce_share: null },
      ci: { ...page().ci, measured: false, reason: "no finished CI run was read for this period", runs: 0, mean_elapsed_seconds: null },
    }));
    show();
    expect(await screen.findByTestId("flow-median")).toHaveTextContent("nothing merged");
    expect(screen.getByTestId("flow-median")).not.toHaveTextContent("0.0 h");
    expect(screen.getByTestId("flow-ci-unmeasured")).toHaveTextContent("Not measured: no finished CI run");
  });

  it("shows the findings when they are not held back", async () => {
    flowPage.mockImplementation(async () => page({
      findings_held: null,
      findings: [{ rule: "rework", stage: "waiting_for_rework", title: "Rework waits are a third of the time", hours: 6, share: 0.333, items: ["GRPH-3"], try: "Bounce with a reason the builder can act on", skill: "graphban-slowdowns" }],
    }));
    show();
    const f = await screen.findByTestId("flow-finding-rework");
    expect(f).toHaveTextContent("Rework waits are a third of the time");
    expect(f).toHaveTextContent("33%");
    expect(f).toHaveTextContent("Try: Bounce with a reason");
    expect(screen.getByTestId("flow-finding-skill-rework")).toHaveTextContent("Run the graphban-slowdowns skill");
  });

  it("choosing a comparison shows both values, the difference and both item counts", async () => {
    const user = userEvent.setup();
    show();
    await screen.findByTestId("flow-merged");
    flowPage.mockImplementation(async () => page({ comparison }));
    await user.selectOptions(screen.getByLabelText("Compare with"), "previous");
    await waitFor(() => expect(flowPage).toHaveBeenLastCalledWith("core", expect.objectContaining({ compare: "previous" })));
    expect(await screen.findByTestId("flow-comparison-counts")).toHaveTextContent("3 items now, 1 before");
    expect(screen.getByTestId("flow-median-compare")).toHaveTextContent("before 3.0 h");
    expect(screen.getByTestId("flow-median-difference")).toHaveTextContent("+3.0 h");
    expect(screen.getByTestId("flow-no-bounce-difference")).toHaveTextContent("−33%");
    expect(screen.getByTestId("flow-p90-compare")).toHaveTextContent("no difference: a side has no value");
  });

  it("a release comparison waits for its date and sends its name", async () => {
    const user = userEvent.setup();
    show();
    await screen.findByTestId("flow-merged");
    await user.selectOptions(screen.getByLabelText("Compare with"), "release");
    expect(flowPage).not.toHaveBeenCalledWith("core", expect.objectContaining({ compare: "release" }));
    await user.type(screen.getByLabelText("Release"), "v1.4.0");
    await user.type(screen.getByLabelText("Release date"), "2026-12-01");
    await waitFor(() => expect(flowPage).toHaveBeenLastCalledWith("core", expect.objectContaining({ compare: "release", at: "2026-12-01", label: "v1.4.0" })));
  });

  it("filters by the performance kind (GRPH-3485)", async () => {
    const user = userEvent.setup();
    show();
    await screen.findByTestId("flow-merged");
    await user.selectOptions(screen.getByLabelText("Kind"), "performance");
    await waitFor(() => expect(flowPage).toHaveBeenLastCalledWith("core", expect.objectContaining({ kind: "performance" })));
  });

  it("filters by kind and PRD", async () => {
    const user = userEvent.setup();
    show();
    await screen.findByTestId("flow-merged");
    await user.selectOptions(screen.getByLabelText("Kind"), "fix");
    await waitFor(() => expect(flowPage).toHaveBeenLastCalledWith("core", expect.objectContaining({ kind: "fix" })));
    await user.selectOptions(screen.getByLabelText("PRD"), "GRPH-P1");
    await waitFor(() => expect(flowPage).toHaveBeenLastCalledWith("core", expect.objectContaining({ kind: "fix", prd: "GRPH-P1" })));
    await user.selectOptions(screen.getByLabelText("Period"), "30");
    await waitFor(() => expect(flowPage).toHaveBeenLastCalledWith("core", expect.objectContaining({ days: 30 })));
  });

  it("a slow item opens to its own timeline", async () => {
    const user = userEvent.setup();
    show();
    await user.click(await screen.findByRole("button", { name: "GRPH-3" }));
    const t = await screen.findByTestId("flow-timeline-GRPH-3");
    expect(flowItem).toHaveBeenCalledWith("core", "GRPH-3");
    expect(t).toHaveTextContent("Building");
    expect(t).toHaveTextContent("Ready to merged: 11.0 h");
    expect(t).toHaveTextContent("not in the total");
  });

  it("says how many items were left out of waiting to merge, and why", async () => {
    flowPage.mockImplementation(async () => page({
      merge_wait_left_out: {
        count: 2, items: ["GRPH-7", "GRPH-8"],
        reasons: [{ reason: "the box could not read the pull request on GitHub: GitHub answered 404", count: 2 }],
        sentence: "2 items are left out of Waiting to merge: the box could not read whether their pull request merged.",
      },
    }));
    show();
    const note = await screen.findByTestId("flow-merge-left-out");
    expect(note).toHaveTextContent("2 items are left out of Waiting to merge");
    expect(note).toHaveTextContent("GitHub answered 404 (2)");
  });

  it("says nothing was left out by saying nothing", async () => {
    show();
    await screen.findByTestId("flow-stage-bar");
    expect(screen.queryByTestId("flow-merge-left-out")).toBeNull();
  });

  it("says when the period is not fully measured", async () => {
    flowPage.mockImplementation(async () => page({ coverage: { measured: false, measured_from: "2026-12-20T00:00:00+00:00", reason: "retention", start: "", end: null } }));
    show();
    expect(await screen.findByTestId("flow-coverage")).toHaveTextContent("retention period");
  });
});

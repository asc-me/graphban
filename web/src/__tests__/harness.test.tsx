import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

import { HarnessView } from "@/features/harness/HarnessView";
import { baselineText, suiteLabel } from "@/features/harness/PerformanceGrid";
import { ProjectProvider } from "@/features/ProjectContext";
import { faceColor } from "@/lib/modelFamily";
import * as queries from "@/lib/queries";
import type { HarnessCell, HarnessReport } from "@/lib/types";

function cell(over: Partial<HarnessCell> = {}): HarnessCell {
  return {
    key: {
      vendor: "gbagent", model: "qwen3.6", binary_version: "0.9.1",
      capability: "other", size_band: "M",
    },
    finished: 12, signed_off: 9, bounced: 3, rate: 0.75, below_floor: false,
    sampling: { first_choice: 6, fallback: 4, explicit: 2, unknown: 0, probe: 0 },
    kind: "other", family: "other", label: "other", leaves: [],
    skew: null, median_seconds: 620,
    cost: { comparable: true, reported: 12, finished: 12, tokens_per_signed_off: 8100,
            tokens_in: 70000, tokens_out: 2900 },
    versions_seen: ["0.9.1"], is_current_version: true,
    series: [
      { week: "2026-W35", finished: 2, signed_off: 1, rate: 0.5, below_floor: true, median_seconds: 700 },
      { week: "2026-W36", finished: 10, signed_off: 8, rate: 0.8, below_floor: false, median_seconds: 600 },
    ],
    ...over,
  };
}

function report(over: Partial<HarnessReport> = {}): HarnessReport {
  return {
    project_id: "core", window_days: 90, versions: "current", floor: 5, skew_share: 0.8,
    generated_at: new Date().toISOString(), cells: [cell()], below_floor_count: 0, ...over,
  };
}

const harness = vi.fn(async () => report());
const harnessRecommendations = vi.fn(async () => ({
  project_id: "core", cards: [] as import("@/lib/types").HarnessCard[], rules: ["R1", "R2", "R3", "R4", "R5", "R6"],
  lessons_drafted: [], window_days: 90, floor: 5,
}));

function guidanceData(over: Partial<import("@/lib/types").HarnessGuidance> = {}): import("@/lib/types").HarnessGuidance {
  return {
    project_id: "core",
    grading_rules: [
      { id: "R1", title: "Promote a cell", detail: "promote", thresholds: { min_finished: 10, min_rate: 0.8 } },
      { id: "R2", title: "Demote a cell", detail: "demote", thresholds: { min_finished: 6, max_rate: 0.25 } },
      { id: "R3", title: "Reorder profile defaults", detail: "reweight", thresholds: { min_n: 8, margin: 0.3, min_families: 2 } },
      { id: "R4", title: "Adjust policy constraint", detail: "policy", thresholds: { min_n: 6, bounce_rate: 0.7, keep_rate: 0.7 } },
      { id: "R5", title: "Reprior", detail: "reprior", thresholds: { min_n: 5, margin: 0.3 } },
      { id: "R6", title: "Install", detail: "install", thresholds: { min_drops: 6, margin: 0.3 } },
    ],
    routing: [{
      function: "B5", effort_band: "M", verdict: "measured", attempts: 10,
      pick: "gbagent:qwen3.6", evidence: "8/10 @ 0.8", fallback: null,
    }],
    generation_stamp: {
      window_days: 90, floor: 5, attempts: 12, supervisors_served: 1,
      generated_at: new Date().toISOString(),
    },
    verdict_rules: [
      { id: "PREFER", detail: "≥80% signed off with at least 5 finished attempts in the window." },
      { id: "OK", detail: "65%–79% signed off." },
      { id: "AVOID", detail: "Under 65%." },
      { id: "PROBE", detail: "No pick above the floor." },
    ],
    fleet_status_text: '{"agents":[],"measured":[]}',
    ...over,
  };
}

const harnessGuidance = vi.fn(async () => guidanceData());
const benchRequest = vi.fn(async () => ({ request: null as import("@/lib/types").BenchRequest | null }));

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => [{ id: "core", name: "Core", tag: "GRPH" }]),
    harness: (...args: unknown[]) => harness(...(args as [])),
    harnessGuidance: (...args: unknown[]) => harnessGuidance(...(args as [])),
    harnessRecommendations: (...args: unknown[]) => harnessRecommendations(...(args as [])),
    benchRequest: (...args: unknown[]) => benchRequest(...(args as [])),
  },
}));

vi.mock("@/lib/queries", async () => {
  const actual = await vi.importActual<typeof import("@/lib/queries")>("@/lib/queries");
  return {
    ...actual,
    useFleet: vi.fn(() => ({ data: { profile: null, policy: null }, refetch: vi.fn() })),
  };
});

/** The detail panel for the first grid cell — the per-cell facts live there now. */
async function openFirstCell() {
  const user = userEvent.setup();
  const cells = await screen.findAllByTestId("harness-grid-cell");
  await user.click(cells[0]);
  return screen.findByTestId("harness-cell-panel");
}

function show() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/harness"]}>
        <ProjectProvider>
          <HarnessView />
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("Harness page", () => {
  it("does not treat a missing surface report as harnesses that match", async () => {
    show();
    expect(await screen.findByTestId("harness-surface-unreported")).toHaveTextContent(
      /not a finding that the harnesses match/i,
    );
    expect(screen.queryByText(/no skills differ/i)).not.toBeInTheDocument();
  });

  it("names a skill one harness loads and another does not", async () => {
    harness.mockResolvedValueOnce(report({
      surface: {
        reported: true,
        reason: "",
        host: "laptop",
        reported_at: "2026-09-28T12:00:00+00:00",
        harnesses: [
          {
            vendor: "grok", installed: true,
            skills_status: "checked", skills_reason: "grok inspect",
            skills: [{ name: "graphban-delegation", source: "project" }],
            mcps_status: "checked", mcps_reason: "",
            mcps: [{ name: "context7", source: "claudeJson" }, { name: "graphban", source: "seat" }],
          },
          {
            vendor: "claude", installed: true,
            skills_status: "checked", skills_reason: "",
            skills: [],
            mcps_status: "checked", mcps_reason: "seat only",
            mcps: [{ name: "graphban", source: "seat" }],
          },
        ],
        skills: {
          compared: ["grok", "claude"], partial: [], reason: "",
          rows: [{
            name: "graphban-delegation", present: ["grok"], absent: ["claude"],
            disabled_on: [], partial_present: [],
          }],
        },
        mcps: {
          compared: ["grok", "claude"], partial: [], reason: "",
          rows: [{
            name: "context7", present: ["grok"], absent: ["claude"],
            disabled_on: [], partial_present: [],
          }],
        },
        notes: [],
      },
    }));
    show();
    const gaps = await screen.findAllByTestId("harness-surface-gap");
    expect(gaps[0]).toHaveTextContent("graphban-delegation");
    expect(gaps[0]).toHaveTextContent(/absent from claude/i);
    expect(gaps[1]).toHaveTextContent("context7");
  });

  it("shows a rate with the sample count that earns it", async () => {
    show();
    await openFirstCell();
    expect(screen.getByTestId("harness-panel-rate")).toHaveTextContent("75%");
    expect(screen.getByTestId("harness-panel-xy")).toHaveTextContent("9/12 signed off");
    expect(screen.getByTestId("harness-panel-sampling")).toHaveTextContent(
      "first choice 6 · fallback 4 · explicit 2 · unknown 0",
    );
  });

  it("draws a thin cell as below the floor and says how far it has to go", async () => {
    harness.mockResolvedValueOnce(
      report({ cells: [cell({ finished: 3, signed_off: 2, rate: 0.667, below_floor: true })],
               below_floor_count: 1 }),
    );
    show();
    await openFirstCell();
    expect(screen.getByTestId("harness-below-floor")).toHaveTextContent(
      "below the floor — 3 of 5 attempts",
    );
    expect(screen.getByTestId("harness-floor-note")).toHaveTextContent("1 of 1 cells");
  });

  it("says no baseline when a cell has none", async () => {
    harness.mockResolvedValueOnce(report());
    show();
    expect(await screen.findByTestId("harness-baseline")).toHaveTextContent("no baseline");
  });

  it("labels a partial or quick result beside no full baseline yet", async () => {
    harness.mockResolvedValueOnce(
      report({ cells: [cell({ baseline: null, baseline_incomplete: {
        status: "partial", label: "12 of 31 tasks", tasks_done: 12, tasks_planned: 31,
        run_id: null, id: "bnb_1" } })] }),
    );
    show();
    const b = await screen.findByTestId("harness-baseline");
    expect(b).toHaveTextContent("no full baseline yet");
    expect(b).toHaveTextContent("12 of 31 tasks");
  });

  it("shows a quick baseline at a version with no natural attempts on its own row (GRPH-2266)", async () => {
    harness.mockResolvedValueOnce(
      report({ cells: [cell({
        key: { vendor: "anthropic", model: "opus", binary_version: "2.1.337 (Claude Code)",
               capability: "other", size_band: "" },
        layer: "baseline", finished: 0, signed_off: 0, bounced: 0, rate: null, below_floor: true,
        sampling: { first_choice: 0, fallback: 0, explicit: 0, unknown: 0, probe: 0 },
        series: [], versions_seen: ["2.1.337 (Claude Code)"], baseline: null,
        baseline_incomplete: { status: "quick", label: "quick", tasks_done: 2, tasks_planned: 3,
                               run_id: null, id: "bnb_37ebe338085b" },
      })] }),
    );
    show();
    const b = await screen.findByTestId("harness-baseline");
    expect(b).toHaveTextContent("no full baseline yet");
    expect(b).toHaveTextContent("quick");
    expect(b).toHaveTextContent("2.1.337");
  });

  it("greys a baseline under the floor and shows its n, suite and version", async () => {
    harness.mockResolvedValueOnce(
      report({ cells: [cell({ baseline: { suite_id: "template", suite_version: "0.1.0", n: 2,
                                           green: 1, rate: 0.5, below_floor: true } })] }),
    );
    show();
    const thin = await screen.findByTestId("harness-baseline");
    expect(thin).toHaveTextContent("n 2");
    expect(thin).toHaveTextContent("template v0.1.0");
    expect(thin).toHaveAttribute("data-below-floor", "true");
    expect(thin).toHaveClass("text-faint");
  });

  it("shows the baseline's excluded count, with reasons in the title", async () => {
    harness.mockResolvedValueOnce(
      report({ cells: [cell({ baseline: { suite_id: "template", suite_version: "0.1.0", n: 3,
                                           green: 3, rate: 1, below_floor: true, excluded: 4,
                                           excluded_reasons: [{ task_id: "t9", reason: "never_registered" }] } })] }),
    );
    show();
    const b = await screen.findByTestId("harness-baseline");
    expect(b).toHaveTextContent("4 excluded");
    expect(b.getAttribute("title")).toContain("never_registered");
  });

  it("shows the newest version's own baseline, never an older version's", async () => {
    // Two binaries of one model pool into one row; only the older one has a baseline.
    const old = cell({
      key: { ...cell().key, binary_version: "0.9.0" },
      versions_seen: ["0.9.0", "0.9.1"], is_current_version: false,
      baseline: { suite_id: "template", suite_version: "0.1.0", binary_version: "0.9.0", n: 9,
                  green: 9, rate: 1, below_floor: false },
    });
    const cur = cell({ versions_seen: ["0.9.0", "0.9.1"], is_current_version: true, baseline: null });
    harness.mockResolvedValueOnce(report({ cells: [old, cur] }));
    show();
    const b = await screen.findByTestId("harness-baseline");
    expect(b).toHaveTextContent("no baseline @ 0.9.1");
    expect(b).not.toHaveTextContent("100%");
    expect(b).toHaveAttribute("data-version", "0.9.1");
  });

  it("names the version a baseline was measured at", async () => {
    const cur = cell({
      versions_seen: ["0.9.0", "0.9.1"], is_current_version: true,
      baseline: { suite_id: "template", suite_version: "0.1.0", binary_version: "0.9.1", n: 8,
                  green: 6, rate: 0.75, below_floor: false },
    });
    const old = cell({ key: { ...cell().key, binary_version: "0.9.0" },
                       versions_seen: ["0.9.0", "0.9.1"], is_current_version: false, baseline: null });
    harness.mockResolvedValueOnce(report({ cells: [old, cur] }));
    show();
    const b = await screen.findByTestId("harness-baseline");
    expect(b).toHaveTextContent("75% n 8 · template v0.1.0 @ 0.9.1");
    expect(b).toHaveAttribute("data-below-floor", "false");
  });

  it("gives a family column a dash, not a false no baseline, and its leaf its own", async () => {
    const leafBaseline = { suite_id: "template", suite_version: "0.1.0", binary_version: "0.9.1",
                           n: 6, green: 3, rate: 0.5, below_floor: false };
    harness.mockResolvedValueOnce(
      report({
        cells: [cell({
          kind: "family", family: "B", label: "family rollup",
          key: { ...cell().key, capability: "B" }, baseline: undefined,
          leaves: [{ ...cell(), kind: "leaf", family: "B", label: "B5",
                     key: { ...cell().key, capability: "B5" }, baseline: leafBaseline }],
        })],
      }),
    );
    show();
    const fam = await screen.findByTestId("harness-baseline");
    expect(fam).toHaveAttribute("data-family", "true");
    expect(fam).not.toHaveTextContent("no baseline");
    await userEvent.setup().click(screen.getByRole("button", { name: /^Expand B into/ }));
    const lines = screen.getAllByTestId("harness-baseline");
    expect(lines.map((l) => l.textContent)).toContain("50% n 6 · template v0.1.0 @ 0.9.1");
  });

  it("renders a baseline-only row for a model natural traffic never ran (GRPH-1876)", async () => {
    // The server's shape for a baseline with no natural cell: a top-level leaf, layer baseline,
    // natural n 0, and the baseline block. It is the only cell for this model.
    const only: HarnessCell = {
      key: { vendor: "anthropic", model: "sonnet", binary_version: "2.1.37", capability: "B5", size_band: "" },
      kind: "leaf", family: "B", label: "B5", layer: "baseline",
      finished: 0, signed_off: 0, bounced: 0, rate: null, below_floor: true,
      sampling: { first_choice: 0, fallback: 0, explicit: 0, unknown: 0, probe: 0 },
      skew: null, median_seconds: null,
      cost: { comparable: false, reported: 0, finished: 0,
              reason: "not comparable: 0 of 0 attempts reported tokens" },
      series: [], versions_seen: ["2.1.37"], is_current_version: true,
      baseline: { suite_id: "template", suite_version: "0.1.0", binary_version: "2.1.37",
                  n: 6, green: 5, rate: 0.833, below_floor: false },
    };
    harness.mockResolvedValueOnce(report({
      capability_set: { leaves: ["B3", "B5"], families: { B: ["B3", "B5"], other: [] },
                        labels: { B: "Layer", B3: "Service", B5: "React component", other: "other" } },
      cells: [only],
    }));
    show();
    const fam = await screen.findByTestId("harness-baseline");
    expect(fam).toHaveAttribute("data-family", "true");
    expect(screen.getAllByText(/sonnet/).length).toBeGreaterThan(0);
    await userEvent.setup().click(screen.getByRole("button", { name: /^Expand Layer into/ }));
    const lines = screen.getAllByTestId("harness-baseline").map((l) => l.textContent);
    expect(lines).toContain("83% n 6 · template v0.1.0 @ 2.1.37");
  });

  it("badges a lopsided cell without changing its rate", async () => {
    harness.mockResolvedValueOnce(
      report({
        cells: [cell({
          finished: 10, signed_off: 9, rate: 0.9,
          sampling: { first_choice: 9, fallback: 0, explicit: 1, unknown: 0, probe: 0 },
          skew: { reason: "first_choice", share: 0.9 },
        })],
      }),
    );
    show();
    await openFirstCell();
    expect(screen.getByTestId("harness-skew")).toHaveTextContent(
      "sampled by preference — 90% first choice",
    );
    expect(screen.getByTestId("harness-panel-rate")).toHaveTextContent("90%");
    expect(screen.getByTestId("harness-panel-xy")).toHaveTextContent("9/10 signed off");
  });

  it("shows no badge when the sampling is mixed", async () => {
    show();
    await openFirstCell();
    expect(screen.queryByTestId("harness-skew")).not.toBeInTheDocument();
  });

  it("states why a cost proxy will not compare instead of printing a zero", async () => {
    harness.mockResolvedValueOnce(
      report({
        cells: [cell({
          cost: { comparable: false, reported: 3, finished: 11,
                  reason: "not comparable: 3 of 11 attempts reported tokens" },
        })],
      }),
    );
    show();
    await openFirstCell();
    expect(screen.getByTestId("harness-panel-cost")).toHaveTextContent(
      "not comparable: 3 of 11 attempts reported tokens",
    );
    expect(screen.getByTestId("harness-panel-cost")).not.toHaveTextContent("0 tokens");
  });

  it("marks a thin week in the series and leaves an unmeasured week absent", async () => {
    show();
    await openFirstCell();
    const bars = screen.getByTestId("harness-panel-weeks").querySelectorAll("[data-thin]");
    expect(bars).toHaveLength(2);
    expect(bars[0]).toHaveAttribute("data-thin", "true");
    expect(bars[1]).toHaveAttribute("data-thin", "false");
  });

  it("offers version history and flags a cell that is not the current build", async () => {
    harness.mockResolvedValueOnce(
      report({
        versions: "all",
        cells: [cell({
          key: { ...cell().key, binary_version: "0.23.0" },
          versions_seen: ["0.23.0", "0.100.0"], is_current_version: false,
        })],
      }),
    );
    show();
    await openFirstCell();
    expect(screen.getByTestId("harness-versions-seen")).toHaveTextContent("0.23.0, 0.100.0");
    expect(screen.getByTestId("harness-versions-seen")).toHaveTextContent("not current");
    expect(screen.getByLabelText("Binary versions")).toBeInTheDocument();
  });

  it("shows the platform average with the band it was served as, never an exact count", async () => {
    harness.mockResolvedValueOnce(
      report({
        platform: { cells_with_overlay: 1, min_orgs: 3, min_n: 20, max_org_share: 0.6 },
        platform_reason: "",
        cells: [cell({ platform: { rate: 0.71, n: "50–199", orgs: 4 } })],
      }),
    );
    show();
    await openFirstCell();
    const overlay = screen.getByTestId("harness-platform");
    expect(overlay).toHaveTextContent("platform average 71% across 4 organisations (n 50–199)");
  });

  it("says why a cell has no platform average instead of leaving it blank", async () => {
    harness.mockResolvedValueOnce(
      report({
        cells: [cell({
          platform: { rate: null,
                      reason: "no platform average: fewer than three organisations contribute here" },
        })],
      }),
    );
    show();
    await openFirstCell();
    expect(screen.getByTestId("harness-platform")).toHaveTextContent(
      "fewer than three organisations contribute here",
    );
  });

  it("says a self-hosted instance has no overlay and why", async () => {
    harness.mockResolvedValueOnce(
      report({
        platform: null,
        platform_reason:
          "no platform average on a self-hosted instance: it is built from other organisations' rollups, and there are none here",
      }),
    );
    show();
    expect(await screen.findByTestId("harness-no-platform")).toHaveTextContent(
      "self-hosted instance",
    );
  });

  it("breaks an org cell down by the projects behind it", async () => {
    harness.mockResolvedValueOnce(
      report({
        scope: "org", org_id: "org_1", projects: ["p_one", "p_two"],
        cells: [cell({ by_project: [
          { project_id: "p_one", finished: 6, signed_off: 6 },
          { project_id: "p_two", finished: 6, signed_off: 3 },
        ] })],
      }),
    );
    show();
    await openFirstCell();
    expect(screen.getByTestId("harness-by-project")).toHaveTextContent(
      "p_one 6/6 · p_two 3/6",
    );
  });

  it("greys an uninstalled row with the reason as the label, not as unmeasured", async () => {
    harness.mockResolvedValueOnce(
      report({
        unavailable: [{
          vendor: "claude", model: "sonnet", capability: "A4",
          reason: "not installed", label: "not installed",
          control: "gbfleet doctor", drops: 6, score: 0.9, layer: "platform",
        }],
      }),
    );
    show();
    expect(await screen.findByTestId("harness-unavailable")).toHaveTextContent("claude:sonnet");
    expect(screen.getByTestId("harness-unavailable-reason")).toHaveTextContent("not installed");
    expect(screen.getByText(/not because it is unmeasured/)).toBeInTheDocument();
  });

  it("says nothing is measured rather than rendering an empty page", async () => {
    harness.mockResolvedValueOnce(report({ cells: [], below_floor_count: 0 }));
    show();
    expect(await screen.findByText(/Nothing measured yet/)).toBeInTheDocument();
    expect(screen.getByTestId("harness-empty")).toHaveTextContent(/gbfleet gets no guidance/);
  });

  it("shows coverage and greys a leaf under a labelled family rollup", async () => {
    harness.mockResolvedValueOnce(
      report({
        coverage: { attempts: 10, with_leaf: 7, rate: 0.7 },
        cells: [cell({
          kind: "family", family: "B", label: "family rollup",
          key: { ...cell().key, capability: "B" },
          finished: 4, signed_off: 2, rate: 0.5, below_floor: true,
          leaves: [{
            ...cell(),
            kind: "leaf", family: "B", label: "B5",
            key: { ...cell().key, capability: "B5" },
            finished: 4, signed_off: 2, rate: 0.5, below_floor: true,
          }],
        })],
        below_floor_count: 1,
      }),
    );
    show();
    expect(await screen.findByTestId("harness-coverage")).toHaveTextContent(
      "Coverage 70% — 7/10 attempts tagged a leaf",
    );
    const strip = screen.getByTestId("harness-leaf-strip");
    expect(strip.querySelector("[data-leaf='B5']")).toHaveAttribute("data-clears", "false");
    await userEvent.setup().click(screen.getByRole("button", { name: /^Expand B into/ }));
    const leaf = screen.getByRole("button", { name: /^gbagent qwen3\.6 B5:/ });
    expect(leaf).toHaveAttribute("data-below-floor", "true");
    expect(leaf).toHaveTextContent("2/4");
    expect(leaf).toHaveTextContent("floor");
  });

  it("shows an other cell with its count rather than hiding it", async () => {
    harness.mockResolvedValueOnce(
      report({
        coverage: { attempts: 3, with_leaf: 0, rate: 0 },
        cells: [cell({ kind: "other", family: "other", label: "other", finished: 3 })],
      }),
    );
    show();
    const other = await screen.findByRole("button", { name: /^gbagent qwen3\.6 other:/ });
    // The fixture's counts, as served — the cell is shown, not hidden or zeroed.
    expect(other).toHaveTextContent("9/3");
    expect(screen.getAllByTestId("harness-grid-col").at(-1)).toHaveTextContent("Other");
  });

  it("shows natural and probe as two numbers, never a sum", async () => {
    harness.mockResolvedValueOnce(
      report({
        cells: [cell({
          finished: 4, signed_off: 4, rate: 1,
          samples: {
            natural: { n: 4, finished: 4, signed_off: 4, rate: 1, below_floor: true },
            probe: { n: 2, finished: 2, signed_off: 0, rate: 0, below_floor: true },
          },
        })],
      }),
    );
    show();
    await openFirstCell();
    const samples = screen.getByTestId("harness-samples");
    expect(samples).toHaveTextContent("natural 4/4");
    expect(samples).toHaveTextContent("probe 0/2");
    expect(samples).not.toHaveTextContent("6");
  });

  it("shows utilization with reporting counts and build vs review cost", async () => {
    harness.mockResolvedValueOnce(
      report({
        cells: [cell({
          utilization: {
            tokens: { comparable: true, reported: 5, finished: 5, tokens_per_signed_off: 1000,
                      tokens_in: 5000, tokens_out: 0 },
            turns: { median: 4, budget_median: 10, reported: 5, finished: 5, reason: null },
            budget_hits: { hits: 1, reported: 5, share: 0.2, reason: null },
          },
          build_cost: { comparable: true, reported: 5, finished: 5, tokens_per_signed_off: 1000,
                        tokens_in: 5000, tokens_out: 0 },
          review_cost: { comparable: false, reported: 0, finished: 3,
                         reason: "not comparable: 0 of 3 reviews reported tokens" },
        })],
      }),
    );
    show();
    await openFirstCell();
    expect(screen.getByTestId("harness-utilization")).toHaveTextContent("median 4 turns");
    expect(screen.getByTestId("harness-panel-cost")).toHaveTextContent("1,000 tokens per signed-off item");
    expect(screen.getByTestId("harness-panel-review-cost")).toHaveTextContent("not comparable: 0 of 3 reviews reported tokens");
  });

  it("labels F cells by touchpoint overlap and greys them under five checks", async () => {
    harness.mockResolvedValueOnce(
      report({
        review_cells: [{
          kind: "review", family: "F", label: "by touchpoint overlap",
          key: { vendor: "anthropic", model: "sonnet", binary_version: "", capability: "A4", size_band: "S" },
          checked: 3, below_floor: true,
          f1: { rate: null, n: 0, false_bounce: 0, confirmed: 0 },
          f2: { rate: 0.3, n: 3, miss: 1, miss_unconfirmed: 1, confirmed: 1, label: "by touchpoint overlap" },
          f3: { unclassified: null, n: 0, other: 0 },
        }],
      }),
    );
    show();
    expect(await screen.findByTestId("harness-f2-label")).toHaveTextContent("by touchpoint overlap");
    expect(screen.getByTestId("harness-review-below-floor")).toHaveTextContent("3 of 5");
  });

  it("folds the reviewer spellings into one row per pair and names a model-less reviewer (GRPH-2095)", async () => {
    const f = (vendor: string, model: string, group: { vendor: string; model: string }, checked: number) => ({
      kind: "review" as const, family: "F" as const, label: "by touchpoint overlap",
      key: { vendor, model, binary_version: "", capability: "A4", size_band: "S" },
      group, checked, below_floor: checked < 5,
      f1: { rate: 1, n: 1, false_bounce: 0, confirmed: 1 },
      f2: { rate: 0.5, n: 2, miss: 1, miss_unconfirmed: 0, confirmed: 1, label: "by touchpoint overlap" },
      f3: { unclassified: null, n: 0, other: 0 },
    });
    harness.mockResolvedValueOnce(
      report({
        review_cells: [
          f("grok", "grok-4.7", { vendor: "xai", model: "grok-4.7" }, 3),
          f("xai", "grok-4.7", { vendor: "xai", model: "grok-4.7" }, 3),
          f("xai", "", { vendor: "xai", model: "" }, 2),
        ],
      }),
    );
    show();
    await screen.findAllByTestId("harness-review-cell");
    const pairs = screen.getAllByTestId("harness-review-pair").map((el) => el.textContent);
    expect(pairs).toEqual(["xai:grok-4.7", "xai · model not reported"]);
    expect(pairs.some((p) => p?.startsWith("grok"))).toBe(false);
    const [folded] = screen.getAllByTestId("harness-review-cell");
    expect(folded).toHaveTextContent("6 checked verdicts");
    expect(within(folded).queryByTestId("harness-review-below-floor")).toBeNull();
    expect(within(folded).getByTestId("harness-f2")).toHaveTextContent("F2 miss 2/4");
  });

  it("composes the profile and policy editors on the performance tab", async () => {
    show();
    await screen.findAllByTestId("harness-grid-cell");
    expect(screen.getByTestId("fleet-profile")).toBeInTheDocument();
    expect(screen.getByTestId("fleet-policy")).toBeInTheDocument();
    expect(screen.getByLabelText("Per-period token cap")).toBeInTheDocument();
    expect(screen.getByTestId("fleet-policy-period")).toBeInTheDocument();
  });

  it("GRPH-2280: shows a tier map row the harness no longer offers, with what it offers", async () => {
    const cell = {
      harness: "agy", tier: "cheap", models: ["gemini-3.8-flash-high"], packaged_model: "gemini-3.8-flash-high",
      override: null, effective_model: "gemini-3.8-flash-high", measured: [], overridden: false, graded_model: null,
      availability: { status: "unavailable", offered: ["gemini-4-hydrogen-high", "gemini-4-hydrogen-low"],
        asked_at: "2026-12-07T10:00:00Z" },
    };
    const ok = { ...cell, harness: "claude", effective_model: "sonnet", availability: { status: "ok", offered: null, asked_at: null } };
    const fallback = vi.mocked(queries.useFleet).getMockImplementation();
    vi.mocked(queries.useFleet).mockReturnValue({
      data: { profile: null, policy: null, matrix: { rows: [], cells: [cell, ok], overridden: false } },
      refetch: vi.fn(),
    } as unknown as ReturnType<typeof queries.useFleet>);
    show();
    const section = await screen.findByTestId("harness-unavailable-rows");
    expect(section).toHaveTextContent("agy/cheap names gemini-3.8-flash-high");
    expect(section).toHaveTextContent("gemini-4-hydrogen-high, gemini-4-hydrogen-low");
    expect(section).not.toHaveTextContent("claude/cheap");
    expect(within(section).getAllByTestId("tier-map-unavailable")).toHaveLength(1);
    if (fallback) vi.mocked(queries.useFleet).mockImplementation(fallback);
  });
});

describe("Harness tabs", () => {
  it("renders four tabs, Capacity last, and defaults to Performance", async () => {
    show();
    await screen.findAllByTestId("harness-grid-cell");
    const tabs = screen.getAllByTestId("harness-tab");
    expect(tabs).toHaveLength(4);
    expect(tabs[0]).toHaveAttribute("data-tab", "performance");
    expect(tabs[0]).toHaveAttribute("aria-selected", "true");
    expect(tabs[1]).toHaveAttribute("data-tab", "guidance");
    expect(tabs[2]).toHaveAttribute("data-tab", "changes");
    expect(tabs[3]).toHaveAttribute("data-tab", "capacity");
    expect(screen.queryByTestId("harness-capacity")).toBeNull();
    expect(screen.queryByTestId("harness-capacity-refused")).toBeNull();
  });

  it("shows the SERVED badge on Guidance when routing was served", async () => {
    show();
    await screen.findAllByTestId("harness-grid-cell");
    const guidanceTab = screen.getAllByTestId("harness-tab")[1];
    expect(await within(guidanceTab).findByTestId("harness-tab-badge")).toHaveTextContent("SERVED");
  });

  it("shows no SERVED badge on Guidance when nothing has been served", async () => {
    harnessGuidance.mockResolvedValueOnce(guidanceData({ routing: [], fleet_status_text: "" }));
    show();
    await screen.findAllByTestId("harness-grid-cell");
    const guidanceTab = screen.getAllByTestId("harness-tab")[1];
    await userEvent.setup().click(guidanceTab);
    // The guidance payload has loaded (empty-state copy is rendered) before asserting absence.
    expect(await screen.findByText(/No measured routing served yet/)).toBeInTheDocument();
    expect(within(guidanceTab).queryByTestId("harness-tab-badge")).toBeNull();
  });

  it("switches to the Guidance tab and shows the routing matrix and grading rules", async () => {
    show();
    const user = userEvent.setup();
    await screen.findAllByTestId("harness-grid-cell");
    const tabs = screen.getAllByTestId("harness-tab");
    await user.click(tabs[1]);
    expect(await screen.findByTestId("guidance-matrix")).toBeInTheDocument();
    expect(screen.getByTestId("guidance-grading-rules")).toBeInTheDocument();
    expect(screen.getAllByTestId("guidance-rule").map((r) => r.getAttribute("data-rule"))).toEqual([
      "PREFER", "OK", "AVOID", "PROBE",
    ]);
  });

  it("guidance matrix has one cell per returned function and band with payload verdict", async () => {
    const routing = [
      { function: "B5", effort_band: "S", verdict: "below_floor", attempts: 3,
        pick: "a:m1", evidence: "1/3 @ 0.33", fallback: null },
      { function: "B5", effort_band: "M", verdict: "measured", attempts: 10,
        pick: "gbagent:qwen3.6", evidence: "8/10 @ 0.8", fallback: "cursor:composer" },
      { function: "H5", effort_band: "L", verdict: "measured", attempts: 8,
        pick: "gbagent:qwen3.6", evidence: "6/8 @ 0.75", fallback: null },
    ];
    harnessGuidance.mockResolvedValueOnce(guidanceData({ routing }));
    show();
    const user = userEvent.setup();
    await screen.findAllByTestId("harness-grid-cell");
    await user.click(screen.getAllByTestId("harness-tab")[1]);
    const cells = await screen.findAllByTestId("guidance-matrix-cell");
    const served = cells.filter((c) => c.getAttribute("data-empty") !== "true");
    expect(served).toHaveLength(3);
    for (const cell of served) {
      const band = cell.getAttribute("data-band")!;
      const fn = cell.getAttribute("data-function")!;
      const row = routing.find((r) => r.function === fn && r.effort_band === band);
      expect(within(cell).getByTestId("guidance-cell-verdict")).toHaveTextContent(row!.verdict);
    }
  });

  it("guidance cell without confidence field does not render a confidence word", async () => {
    harnessGuidance.mockResolvedValueOnce(guidanceData({
      routing: [{
        function: "B5", effort_band: "M", verdict: "measured", attempts: 10,
        pick: "gbagent:qwen3.6", evidence: "8/10 @ 0.8", fallback: null,
      }],
    }));
    show();
    const user = userEvent.setup();
    await screen.findAllByTestId("harness-grid-cell");
    await user.click(screen.getAllByTestId("harness-tab")[1]);
    const cells = await screen.findAllByTestId("guidance-matrix-cell");
    const cell = cells.find((c) => c.getAttribute("data-band") === "M" && c.getAttribute("data-empty") !== "true");
    expect(cell).toBeTruthy();
    expect(within(cell!).getByTestId("guidance-confidence-absent")).toBeInTheDocument();
    for (const word of ["PREFER", "OK", "AVOID", "PROBE"]) {
      expect(within(cell!).queryByText(word)).toBeNull();
    }
    expect(within(cell!).queryByTestId("guidance-cell-confidence")).toBeNull();
  });

  it("Copy on Guidance writes the served routing text, and shows that text", async () => {
    const clipSpy = vi.spyOn(
      await import("@/lib/clipboard"),
      "copyText",
    ).mockResolvedValue(true);
    const served = "# gbfleet routing guidance · GRPH\n[B5 React]\n  M  PREFER gbagent:qwen3.6  80%";
    harnessGuidance.mockResolvedValueOnce(guidanceData({ served_text: served }));
    show();
    const user = userEvent.setup();
    await screen.findAllByTestId("harness-grid-cell");
    await user.click(screen.getAllByTestId("harness-tab")[1]);
    expect(await screen.findByTestId("guidance-fleet-status")).toHaveTextContent("PREFER gbagent:qwen3.6");
    await user.click(screen.getByTestId("guidance-fleet-status-copy"));
    expect(clipSpy).toHaveBeenCalledWith(served);
    clipSpy.mockRestore();
  });

  it("an older server with no served text falls back to the fleet_status text", async () => {
    const clipSpy = vi.spyOn(
      await import("@/lib/clipboard"),
      "copyText",
    ).mockResolvedValue(true);
    const body = '{"agents":[],"measured":[]}';
    harnessGuidance.mockResolvedValueOnce(guidanceData({ fleet_status_text: body }));
    show();
    const user = userEvent.setup();
    await screen.findAllByTestId("harness-grid-cell");
    await user.click(screen.getAllByTestId("harness-tab")[1]);
    await user.click(await screen.findByTestId("guidance-fleet-status-copy"));
    expect(clipSpy).toHaveBeenCalledWith(body);
    clipSpy.mockRestore();
  });

  it("switches to the Changes tab and shows recommendations and no probe-start UI", async () => {
    harnessRecommendations.mockResolvedValue({
      project_id: "core",
      cards: [{
        rule: "R1", key: "R1:test", evidence_hash: "abc",
        title: "test card", detail: "test detail",
        cells: [], siblings: [],
        draft: { where: "test" },
        replay: { considered: 0, changed: 0, skipped_no_resolution: 0, truncated: false, moves: [], summary: "" },
        thresholds: {}, state: "new" as const, previously: null,
      }],
      rules: ["R1"], lessons_drafted: [], window_days: 90, floor: 5,
    });
    show();
    const user = userEvent.setup();
    await screen.findAllByTestId("harness-grid-cell");
    const tabs = screen.getAllByTestId("harness-tab");
    await user.click(tabs[2]);
    expect(await screen.findByTestId("harness-cards")).toBeInTheDocument();
    harnessRecommendations.mockResolvedValue({
      project_id: "core", cards: [], rules: ["R1", "R2", "R3", "R4", "R5", "R6"],
      lessons_drafted: [], window_days: 90, floor: 5,
    });
    expect(screen.queryByTestId("harness-probe-panel")).not.toBeInTheDocument();
    expect(screen.queryByTestId("harness-probe-start")).not.toBeInTheDocument();
    expect(screen.getByText(/This page changes nothing/)).toBeInTheDocument();
    expect(screen.getByText(/R1 and R2 hand you evidence text/)).toBeInTheDocument();
  });

  it("badges the Changes tab with the default-filter count and gives the total in its tooltip", async () => {
    const mk = (rule: string, n: number) => ({
      rule, key: `${rule}:${n}`, evidence_hash: "abc",
      title: `${rule} card ${n}`, detail: "d",
      cells: [], siblings: [],
      draft: { where: "test" },
      replay: { considered: 0, changed: 0, skipped_no_resolution: 0, truncated: false, moves: [], summary: "" },
      thresholds: {}, state: "new" as const, previously: null,
    });
    harnessRecommendations.mockResolvedValue({
      project_id: "core",
      cards: [mk("R2", 1), mk("R5", 1), mk("R5", 2), mk("R5", 3), mk("R7", 1)],
      rules: ["R1", "R2", "R3", "R4", "R5", "R6", "R7"], lessons_drafted: [], window_days: 90, floor: 5,
    });
    show();
    await screen.findAllByTestId("harness-grid-cell");
    const changesTab = screen.getAllByTestId("harness-tab")[2];
    const badge = await within(changesTab).findByTestId("harness-tab-badge");
    expect(badge).toHaveTextContent(/^2$/);
    expect(badge).toHaveAttribute("title", "5 cards in total");
    harnessRecommendations.mockResolvedValue({
      project_id: "core", cards: [], rules: ["R1", "R2", "R3", "R4", "R5", "R6"],
      lessons_drafted: [], window_days: 90, floor: 5,
    });
  });

  it("shows one S/M/L effort curve per harness row and not XS or XL", async () => {
    harness.mockResolvedValueOnce(
      report({
        cells: [
          cell({ key: { ...cell().key, size_band: "S" }, finished: 10, signed_off: 8, rate: 0.8 }),
          cell({ key: { ...cell().key, size_band: "M" }, finished: 10, signed_off: 6, rate: 0.6 }),
          cell({ key: { ...cell().key, size_band: "L" }, finished: 10, signed_off: 4, rate: 0.4 }),
          cell({ key: { ...cell().key, size_band: "XS" }, finished: 10, signed_off: 7, rate: 0.7 }),
          cell({ key: { ...cell().key, size_band: "XL" }, finished: 10, signed_off: 5, rate: 0.5 }),
          cell({ key: { ...cell().key, size_band: "S" }, finished: 3, signed_off: 2, rate: 0.667, below_floor: true }),
          cell({
            key: { ...cell().key, vendor: "anthropic", model: "opus", size_band: "M" },
            finished: 12,
            signed_off: 9,
            rate: 0.75,
          }),
        ],
      }),
    );
    show();
    const rows = await screen.findAllByTestId("harness-effort-row");
    expect(rows).toHaveLength(2);
    const bandNames = screen
      .getAllByTestId("harness-effort-band")
      .map((b) => b.querySelector("[data-band]")?.getAttribute("data-band"))
      .filter(Boolean);
    expect(bandNames).toEqual(expect.arrayContaining(["S", "M", "L"]));
    expect(bandNames).not.toEqual(expect.arrayContaining(["XS", "XL"]));
  });

  it("draws a below-floor effort band as a dashed bar and still lists that harness", async () => {
    harness.mockResolvedValueOnce(
      report({
        cells: [
          cell({
            key: { ...cell().key, vendor: "local", model: "qwen", size_band: "S" },
            finished: 3, signed_off: 1, rate: 0.333, below_floor: true,
          }),
          cell({
            key: { ...cell().key, vendor: "local", model: "qwen", size_band: "M" },
            finished: 2, signed_off: 1, rate: 0.5, below_floor: true,
          }),
        ],
      }),
    );
    show();
    const row = (await screen.findAllByTestId("harness-effort-row")).find((r) => r.textContent?.includes("local:qwen"))!;
    const s = within(row).getAllByTestId("harness-effort-band").find((b) => b.querySelector("[data-band='S']"))!;
    expect(s.querySelector("[data-band='S']")).toHaveAttribute("data-below-floor", "true");
    expect(s).toHaveTextContent("33");
    const l = within(row).getAllByTestId("harness-effort-band").find((b) => b.querySelector("[data-band='L']"))!;
    expect(l.querySelector("[data-band='L']")).toHaveAttribute("data-below-floor", "true");
    expect(l).toHaveTextContent("—");
  });

  it("shows the generation stamp and As served on the Guidance tab", async () => {
    show();
    const user = userEvent.setup();
    await screen.findAllByTestId("harness-grid-cell");
    const tabs = screen.getAllByTestId("harness-tab");
    await user.click(tabs[1]);
    const asServed = await screen.findByTestId("guidance-as-served");
    expect(asServed).toBeInTheDocument();
    expect(screen.getByTestId("guidance-fleet-status")).toHaveTextContent('{"agents":[],"measured":[]}');
    expect(asServed).toHaveTextContent("Nothing here is hidden from the agents.");
    expect(screen.getByTestId("guidance-generation-stamp")).toHaveTextContent("90d window · floor 5 · 12 attempts");
    expect(screen.getByTestId("guidance-generation-stamp")).toHaveTextContent("served to 1 supervisor");
  });

  it("renders the verdict rules from the fetched payload", async () => {
    harnessGuidance.mockResolvedValueOnce(guidanceData({
      verdict_rules: [{ id: "AVOID", detail: "Under 61% on this server." }],
    }));
    show();
    const user = userEvent.setup();
    await screen.findAllByTestId("harness-grid-cell");
    await user.click(screen.getAllByTestId("harness-tab")[1]);
    const rule = await screen.findByTestId("guidance-rule");
    expect(rule).toHaveAttribute("data-rule", "AVOID");
    expect(rule).toHaveTextContent("Under 61% on this server.");
  });

  it("CALL sabotage: no verdict_rules leaves the rules section saying so", async () => {
    harnessGuidance.mockResolvedValueOnce(guidanceData({ verdict_rules: undefined }));
    show();
    const user = userEvent.setup();
    await screen.findAllByTestId("harness-grid-cell");
    await user.click(screen.getAllByTestId("harness-tab")[1]);
    expect(await screen.findByTestId("guidance-grading-rules")).toBeInTheDocument();
    expect(screen.queryAllByTestId("guidance-rule")).toHaveLength(0);
    expect(screen.getByTestId("guidance-grading-rules")).toHaveTextContent("does not send its verdict rules");
  });

  it("shows the server's verdict, confidence, pick and fallback in a guidance cell", async () => {
    harnessGuidance.mockResolvedValueOnce(guidanceData({
      routing: [{
        function: "B5", label: "React component and state", effort_band: "S", verdict: "PREFER",
        confidence: "high", attempts: 10, signed_off: 9, rate: 0.9, pick: "gbagent:qwen3.6",
        evidence: "90% · 9/10", fallback: "cursor:composer", fallback_rate: 0.8, cheaper: false,
      }],
    }));
    show();
    const user = userEvent.setup();
    await screen.findAllByTestId("harness-grid-cell");
    await user.click(screen.getAllByTestId("harness-tab")[1]);
    const row = await screen.findByTestId("guidance-matrix-row");
    expect(row).toHaveTextContent("React component and state");
    const cell = within(row).getAllByTestId("guidance-matrix-cell").find((c) => c.getAttribute("data-band") === "S")!;
    expect(within(cell).getByTestId("guidance-cell-verdict")).toHaveTextContent("PREFER");
    expect(within(cell).getByTestId("guidance-cell-confidence")).toHaveTextContent("high");
    expect(cell).toHaveTextContent("90% · 9/10");
    expect(cell).toHaveTextContent("then cursor:composer 80%");
  });
});

describe("Harness grid", () => {
  describe("harness × function grid", () => {
    // The served shape (backend/app/services/harness.py `_as_grid`): one family rollup per
    // vendor, model, version, family and band, with the measured leaves nested under it.
    const leaf = (model: string, capability: string, finished: number, signed_off: number, size_band = "M") =>
      cell({
        kind: "leaf", family: capability[0], label: capability, leaves: undefined,
        key: { ...cell().key, vendor: "claude", model, capability, size_band },
        finished, signed_off, rate: finished ? signed_off / finished : null, below_floor: finished < 5,
      });
    const fam = (leaves: HarnessCell[]) => {
      const { model, vendor, size_band } = leaves[0].key;
      const family = leaves[0].key.capability[0];
      const finished = leaves.reduce((s, l) => s + l.finished, 0);
      const signed_off = leaves.reduce((s, l) => s + l.signed_off, 0);
      return cell({
        kind: "family", family, label: "family rollup",
        key: { ...cell().key, vendor, model, capability: family, size_band },
        finished, signed_off, rate: finished ? signed_off / finished : null, below_floor: finished < 5,
        leaves,
      });
    };
    const catalog = {
      leaves: ["A1", "A2", "A3", "A4", "A5", "B3", "B5"],
      families: { A: ["A1", "A2", "A3", "A4", "A5"], B: ["B3", "B5"], other: [] },
      labels: {
        A: "Change shape", A1: "Localised fix", A2: "Feature slice", A3: "Behaviour-preserving refactor",
        A4: "Schema and migration", A5: "Deletion and cleanup", B: "Layer", B3: "Service and domain logic",
        B5: "React component and state", other: "other",
      },
    };
    const gridReport = () =>
      report({
        capability_set: catalog,
        cells: [
          fam([leaf("opus", "A1", 10, 9), leaf("opus", "A2", 8, 4), leaf("opus", "A3", 6, 6), leaf("opus", "A4", 7, 7)]),
          fam([leaf("sonnet", "A1", 6, 5, "S")]),
          fam([leaf("sonnet", "A1", 20, 10), leaf("sonnet", "A2", 3, 1), leaf("sonnet", "A3", 9, 3), leaf("sonnet", "A4", 5, 5)]),
          fam([leaf("haiku", "A1", 12, 6), leaf("haiku", "A2", 12, 12), leaf("haiku", "A3", 5, 2), leaf("haiku", "A4", 6, 1)]),
        ],
        below_floor_count: 0,
      });
    const gridCell = (name: RegExp) => screen.getByRole("button", { name });

    it("hide below-floor leaves a sentence that a blank cell means too few attempts", async () => {
      harness.mockResolvedValueOnce(gridReport());
      show();
      const user = userEvent.setup();
      await screen.findByTestId("harness-grid");
      await user.click(screen.getByTestId("harness-hide-below-floor"));
      expect(screen.getByTestId("harness-hide-below-floor-note")).toHaveTextContent(/too few attempts, not none/);
    });

    it("draws one Agent Face per harness and model row, its family from the shared module (GRPH-2943)", async () => {
      harness.mockResolvedValueOnce(gridReport());
      show();
      await screen.findByTestId("harness-grid");
      const rows = screen.getAllByTestId("harness-grid-row");
      for (const row of rows) {
        const faces = within(row).getAllByTestId("agent-face");
        expect(faces).toHaveLength(1);
        expect(faces[0]).toHaveAttribute("data-family", "Anthropic");
        expect(within(row).getByTestId("agent-face-shape")).toHaveAttribute("fill", faceColor("claude", "opus"));
      }
      // Rate bars grow once, over the overlay duration (`kit.css` .kit-grow).
      expect(document.querySelectorAll('[data-testid="harness-grid"] .kit-grow').length).toBeGreaterThan(0);
    });

    it("renders one row per model and one column per catalog leaf, out of the nested leaves", async () => {
      harness.mockResolvedValueOnce(gridReport());
      show();
      const user = userEvent.setup();
      await screen.findByTestId("harness-grid");
      await user.click(screen.getByRole("button", { name: /^Expand Change shape/ }));
      expect(screen.getAllByTestId("harness-grid-row")).toHaveLength(3);
      // The family summary stays, and all five of its functions slide in beside it.
      expect(screen.getAllByTestId("harness-grid-col").map((c) => c.textContent)).toEqual([
        "A · Change shapeA1–A5 · 5 leaves", "Localised fixA1", "Feature sliceA2",
        "Behaviour-preserving refactorA3", "Schema and migrationA4", "Deletion and cleanupA5",
      ]);
      // 3 rows × (1 family + 4 functions with attempts); A5 has none, so it is a dash.
      expect(screen.getAllByTestId("harness-grid-cell")).toHaveLength(15);
      const first = gridCell(/^claude opus A1:/);
      expect(first).toHaveTextContent("90%");
      expect(first).toHaveTextContent("9/10");
      expect(first.getAttribute("data-rollup")).toBe("false");
    });

    it("marks a below-floor cell and still shows its numbers", async () => {
      harness.mockResolvedValueOnce(gridReport());
      show();
      const user = userEvent.setup();
      await screen.findByTestId("harness-grid");
      await user.click(screen.getByRole("button", { name: /^Expand Change shape/ }));
      const low = gridCell(/^claude sonnet A2:/);
      expect(low.getAttribute("data-below-floor")).toBe("true");
      expect(low).toHaveTextContent("1/3");
      expect(low.getAttribute("aria-label")).toMatch(/below the floor/);
    });

    it("shows the family rollup in the family column while no leaf clears the floor, and other last", async () => {
      harness.mockResolvedValueOnce(
        report({
          capability_set: catalog,
          cells: [
            fam([leaf("opus", "A1", 10, 9)]),
            fam([leaf("haiku", "B3", 1, 1), leaf("haiku", "B5", 2, 1)]),
            fam([leaf("opus", "B5", 6, 3)]),
            cell({ key: { ...cell().key, vendor: "claude", model: "haiku", capability: "other" }, finished: 4, signed_off: 2 }),
          ],
          below_floor_count: 2,
        }),
      );
      show();
      const user = userEvent.setup();
      await screen.findByTestId("harness-grid");
      await user.click(screen.getByRole("button", { name: /^Expand Change shape/ }));
      expect(screen.getAllByTestId("harness-grid-col").map((c) => c.textContent)).toEqual(
        expect.arrayContaining(["Localised fixA1", "B · LayerB3–B5 · 2 leaves", "Otherno leaf"]),
      );
      const expandB = screen.getAllByTestId("harness-grid-family-expand").find((b) => b.getAttribute("data-family") === "B");
      await user.click(expandB!);
      expect(screen.getAllByTestId("harness-grid-col").map((c) => c.textContent)).toEqual(
        expect.arrayContaining(["React component and stateB5"]),
      );
      const rollup = gridCell(/^claude haiku B family rollup:/);
      expect(rollup.getAttribute("data-rollup")).toBe("true");
      expect(rollup).toHaveTextContent("2/3");
      // A thin function still gets its own cell — dashed, tagged floor, numbers kept.
      expect(gridCell(/^claude haiku B5:/)).toHaveAttribute("data-below-floor", "true");
      expect(gridCell(/^claude haiku B5:/)).toHaveTextContent("1/2");
      expect(gridCell(/^claude opus B5:/)).toHaveTextContent("3/6");
      expect(gridCell(/^claude haiku other:/)).toHaveTextContent("2/4");
    });

    it("opens a detail panel naming the model, capability and x/y", async () => {
      harness.mockResolvedValueOnce(gridReport());
      show();
      const user = userEvent.setup();
      await screen.findByTestId("harness-grid");
      await user.click(screen.getByRole("button", { name: /^Expand Change shape/ }));
      await user.click(gridCell(/^claude opus A1:/));
      const panel = await screen.findByTestId("harness-cell-panel");
      expect(within(panel).getByTestId("harness-panel-title")).toHaveTextContent("claude:opus");
      expect(within(panel).getByTestId("harness-panel-cap")).toHaveTextContent("A1");
      expect(within(panel).getByTestId("harness-panel-xy")).toHaveTextContent("9/10");
    });

    it("labels a row with no vendor or model Unattributed, last, with its runs", async () => {
      const blank = (capability: string, finished: number) => {
        const l = leaf("x", capability, finished, 1);
        return { ...l, key: { ...l.key, vendor: "", model: "" } };
      };
      harness.mockResolvedValueOnce(
        report({ capability_set: catalog, cells: [fam([blank("A1", 13)]), fam([leaf("opus", "A1", 10, 9)])], below_floor_count: 0 }),
      );
      show();
      await screen.findByTestId("harness-grid");
      const rows = screen.getAllByTestId("harness-grid-row");
      expect(rows).toHaveLength(2);
      expect(rows[1]).toHaveTextContent("Unattributed");
      expect(rows[1]).toHaveTextContent("13 runs");
      expect(rows[0]).not.toHaveTextContent("Unattributed");
    });

    it("a vendor-only row's panel title has no trailing colon", async () => {
      const l = leaf("x", "A1", 10, 9);
      const only = { ...l, key: { ...l.key, vendor: "alibaba", model: "" } };
      harness.mockResolvedValueOnce(report({ capability_set: catalog, cells: [fam([only])], below_floor_count: 0 }));
      show();
      const user = userEvent.setup();
      await screen.findByTestId("harness-grid");
      await user.click(screen.getByRole("button", { name: /^Expand Change shape/ }));
      await user.click(gridCell(/^alibaba A1:/));
      expect(screen.getByTestId("harness-panel-title").textContent).toBe("alibaba · model not reported");
    });

    it("the effort filter restricts the cell numbers to that band, counted on the leaves", async () => {
      harness.mockResolvedValueOnce(gridReport());
      show();
      const user = userEvent.setup();
      await screen.findByTestId("harness-grid");
      await user.click(screen.getByRole("button", { name: /^Expand Change shape/ }));
      expect(gridCell(/^claude sonnet A1:/)).toHaveTextContent("15/26");
      await user.click(gridCell(/^claude sonnet A1:/));
      expect(screen.getByTestId("harness-panel-bands")).toHaveTextContent("S 5/6 · M 10/20");
      // Both bands agree, so one value is stated rather than repeated per band.
      expect(screen.getByTestId("harness-panel-median")).toHaveTextContent(/^median620s per attempt$/);
      expect(screen.getByTestId("harness-panel-cost")).toHaveTextContent("8,100 tokens per signed-off item");
      await user.click(screen.getByRole("button", { name: "S" }));
      expect(gridCell(/^claude sonnet A1:/)).toHaveTextContent("5/6");
      expect(screen.queryByRole("button", { name: /^claude opus A1:/ })).not.toBeInTheDocument();
    });

    it("the effort curve counts the nested leaves, not the rollups", async () => {
      harness.mockResolvedValueOnce(gridReport());
      show();
      const opusRow = (await screen.findAllByTestId("harness-effort-row")).find((r) => r.textContent?.includes("claude:opus"))!;
      const m = within(opusRow)
        .getAllByTestId("harness-effort-band")
        .find((b) => b.querySelector("[data-band='M']"))!;
      // M leaves on claude:opus: 26 signed off / 31 finished across A1–A4.
      expect(m).toHaveTextContent("84");
    });

    it("a collapsed family shows which leaves have cleared the floor", async () => {
      harness.mockResolvedValueOnce(gridReport());
      show();
      await screen.findByTestId("harness-grid");
      const strip = screen.getAllByTestId("harness-leaf-strip")[0];
      expect(strip).toHaveTextContent("4/5 leaves measured");
      expect(strip.querySelector("[data-leaf='A5']")).toHaveAttribute("data-clears", "false");
      expect(strip.querySelector("[data-leaf='A1']")).toHaveAttribute("data-clears", "true");
    });

    it("says rates stay visible until hide-below-floor removes a row with nothing above the floor", async () => {
      harness.mockResolvedValueOnce(
        report({
          capability_set: catalog,
          cells: [
            fam([leaf("opus", "A1", 10, 9)]),
            fam([leaf("haiku", "A1", 2, 1)]),
          ],
          below_floor_count: 1,
        }),
      );
      show();
      const user = userEvent.setup();
      await screen.findByTestId("harness-grid");
      expect(screen.getByTestId("harness-floor-note")).toHaveTextContent(
        /their rates are shown because hiding them would read as having none/i,
      );
      expect(screen.getAllByTestId("harness-grid-row")).toHaveLength(2);
      await user.click(screen.getByTestId("harness-hide-below-floor"));
      expect(screen.getByTestId("harness-hide-below-floor-note")).toHaveTextContent("1 pair with nothing above it removed");
      expect(screen.getByTestId("harness-hide-below-floor-note")).toHaveTextContent(/too few attempts, not none/);
      expect(screen.getAllByTestId("harness-grid-row")).toHaveLength(1);
    });
  });

  // GRPH-2258: the box stores suite_version as `<suite id>@<version>`; one `v`, never `vv`.
  it("labels a suite version once, dropping the stored suite-id prefix", () => {
    const b = { suite_id: "template", suite_version: "gbfleet-template@1.0.1", n: 4, green: 3,
                rate: 0.75, below_floor: false } as unknown as Parameters<typeof baselineText>[0];
    const text = baselineText(b, "0.18.58");
    expect(text).toContain("template v1.0.1 @ 0.18.58");
    expect(text).not.toContain("vgbfleet");
    expect(suiteLabel("repo", "repo@2")).toBe("repo v2");
    expect(suiteLabel("template", "1.0.1")).toBe("template v1.0.1");
    expect(suiteLabel("template", "v1.0.1")).toBe("template v1.0.1");
  });
});

type BenchTask = import("@/lib/types").BenchTask;
type BenchPair = import("@/lib/types").BenchPair;

function benchTask(over: Partial<BenchTask> = {}): BenchTask {
  return {
    task_id: "t", state: "pending", outcome: "", detail: "", claimed_by: null,
    lease_expires_at: null, drain: null, binary_version: "", ...over,
  };
}

function benchPair(over: Partial<BenchPair> = {}): BenchPair {
  return {
    vendor: "anthropic", model: "opus", state: "pending", baseline_id: null,
    failure: "", skip_reason: "", tasks: [], ...over,
  };
}

function benchWith(pairs: BenchPair[]) {
  benchRequest.mockResolvedValueOnce({
    request: {
      id: "446c301d", project_id: "core", requested_by: "person", suite: "quick",
      status: "running", claimed_by: null, lease_expires_at: null, pairs,
      current: { vendor: "anthropic", model: "opus" }, failure: "", last_task_at: null,
      created_at: null, started_at: null, finished_at: null,
    },
  });
}

describe("Bench request panel pair lines (GRPH-2267)", () => {
  it("counts tasks done of tasks planned on a running and a pending pair", async () => {
    benchWith([
      benchPair({
        state: "running",
        tasks: [
          benchTask({ task_id: "a", state: "done", outcome: "sign_off" }),
          benchTask({ task_id: "b", state: "running" }),
          benchTask({ task_id: "c" }),
        ],
      }),
      benchPair({ model: "sonnet", tasks: [benchTask(), benchTask(), benchTask()] }),
    ]);
    show();
    const lines = await screen.findAllByTestId("bench-pair");
    expect(lines[0]).toHaveTextContent("anthropic:opus — running · 1 of 3 tasks");
    expect(lines[1]).toHaveTextContent("anthropic:sonnet — pending · 0 of 3 tasks");
  });

  it("says no baseline was posted for a done pair whose every task errored", async () => {
    const errored = [0, 1, 2].map((i) =>
      benchTask({ task_id: `t${i}`, state: "done", outcome: "harness_error" }));
    benchWith([
      benchPair({ vendor: "gbagent", model: "qwen3-coder:30b", state: "done", baseline_id: null, tasks: errored }),
      benchPair({
        state: "done", baseline_id: "bl-7",
        tasks: errored.map((t) => ({ ...t, outcome: "sign_off" })),
      }),
    ]);
    show();
    const lines = await screen.findAllByTestId("bench-pair");
    expect(lines[0]).toHaveTextContent(
      "gbagent:qwen3-coder:30b — 3 of 3 tasks · 3 harness_error · no baseline posted",
    );
    expect(lines[0]).not.toHaveTextContent(/recorded/);
    expect(lines[1]).toHaveTextContent("anthropic:opus — baseline bl-7 · 3 of 3 tasks");
  });
});

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { HarnessView } from "@/features/harness/HarnessView";
import { SavingsPanel, calibrationFigures, duration, reasonText, usd } from "@/features/harness/SavingsPanel";
import { ProjectProvider } from "@/features/ProjectContext";
import type { HarnessSavings, SavingsGroup, SavingsScorer } from "@/lib/types";

function group(over: Partial<SavingsGroup> = {}): SavingsGroup {
  return {
    n: 180, signed_off: 120, sign_off_rate: 0.667, signed_off_items: 150,
    wall_seconds_per_sign_off: 1800, tokens_per_sign_off: 90000, wall_reported: 200,
    tokens_reported: 200, size_bands: { S: 60, M: 90, L: 30 }, below_floor: false, ...over,
  };
}

function scorer(over: Partial<SavingsScorer> = {}): SavingsScorer {
  return {
    head: "tier-scorer-20261130-ab12cd34", below_floor: false,
    routed: group(), holdout: group({ n: 24, signed_off: 12, sign_off_rate: 0.5, wall_seconds_per_sign_off: 5400, tokens_per_sign_off: 120000 }),
    frontier_routed: 70, cheap_failures_avoided: 35, cheap_sign_offs_forgone: 35,
    saved_per_sign_off: { wall_seconds: 3600, tokens: 30000 }, ...over,
  };
}

function payload(over: Partial<HarnessSavings> = {}): HarnessSavings {
  return {
    project_id: "core", window_days: 90, floor: 20, per_scorer: true, estimate: true,
    scorers: [scorer()],
    calibration: { head: "tier-scorer-20261130-ab12cd34", s0: { pass: true, metrics: { auc: 0.741 }, accept_threshold: 0.66 } },
    ...over,
  };
}

const harnessSavings = vi.fn(async (_p: string, _o?: { windowDays?: number }) => payload());
const harness = vi.fn(async () => ({
  project_id: "core", window_days: 90, versions: "current", floor: 5, skew_share: 0.8,
  generated_at: new Date().toISOString(), cells: [], below_floor_count: 0, unavailable: [],
}));

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => [{ id: "core", name: "Core", tag: "GRPH" }]),
    harness: (...a: unknown[]) => harness(...(a as [])),
    harnessSavings: (...a: unknown[]) => harnessSavings(...(a as [string, { windowDays?: number }])),
    harnessGuidance: vi.fn(async () => undefined),
    harnessRecommendations: vi.fn(async () => ({ cards: [] })),
    benchRequest: vi.fn(async () => ({ request: null })),
    createBenchRequest: vi.fn(async () => undefined),
  },
}));

vi.mock("@/lib/queries", async () => {
  const actual = await vi.importActual<typeof import("@/lib/queries")>("@/lib/queries");
  return { ...actual, useFleet: vi.fn(() => ({ data: { profile: null, policy: null }, refetch: vi.fn() })) };
});

function wrap(ui: React.ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

describe("SavingsPanel", () => {
  beforeEach(() => {
    harnessSavings.mockReset();
    harnessSavings.mockImplementation(async () => payload());
  });

  it("shows both groups' n and the measured figures beside the scorer's calibration", async () => {
    wrap(<SavingsPanel projectId="core" />);
    const row = await screen.findByTestId("savings-scorer");
    expect(row).toHaveAttribute("data-below-floor", "false");
    expect(within(row).getByTestId("savings-routed-n")).toHaveTextContent("n=180");
    expect(within(row).getByTestId("savings-holdout-n")).toHaveTextContent("n=24");
    expect(within(row).getByTestId("savings-routed")).toHaveTextContent("67%");
    expect(within(row).getByTestId("savings-holdout")).toHaveTextContent("1.5h");
    const est = within(row).getByTestId("savings-estimates");
    expect(est).toHaveTextContent("saved per sign-off: 1.0h wall");
    expect(est).toHaveTextContent("30,000 tokens");
    expect(est).toHaveTextContent("cheap failures avoided ≈ 35");
    expect(screen.queryByTestId("savings-below-floor")).toBeNull();

    const cal = screen.getByTestId("savings-calibration");
    expect(within(cal).getByTestId("savings-calibration-head")).toHaveTextContent("tier-scorer-20261130-ab12cd34");
    expect(cal).toHaveTextContent("gate passed");
    expect(cal).toHaveTextContent("auc 0.741");
    expect(harnessSavings).toHaveBeenCalledWith("core", { windowDays: 90 });
  });

  it("greys a below-floor window, keeps its n, and never calls it a saving", async () => {
    harnessSavings.mockImplementation(async () => payload({
      scorers: [scorer({ below_floor: true, holdout: group({ n: 4, below_floor: true }) })],
    }));
    wrap(<SavingsPanel projectId="core" />);
    const row = await screen.findByTestId("savings-scorer");
    expect(row).toHaveAttribute("data-below-floor", "true");
    expect(row.className).toContain("text-faint");
    expect(within(row).getByTestId("savings-below-floor")).toHaveTextContent(
      "below the floor — routed n=180, holdout n=4 of 20 per group. Not a saving.",
    );
    expect(within(row).getByTestId("savings-holdout-n")).toHaveTextContent("n=4");
    expect(within(row).getByTestId("savings-estimates")).not.toHaveTextContent("saved per sign-off");
  });

  it("renders token means as whole numbers and one minus sign for negatives (GRPH-2482)", async () => {
    harnessSavings.mockImplementation(async () => payload({
      scorers: [scorer({
        below_floor: true,
        routed: group({ tokens_per_sign_off: 1799600.1 }),
        saved_per_sign_off: { wall_seconds: -660, tokens: -3976810.1 },
      })],
    }));
    wrap(<SavingsPanel projectId="core" />);
    const row = await screen.findByTestId("savings-scorer");
    expect(row).toHaveTextContent("1,799,600");
    expect(row).not.toHaveTextContent("1,799,600.1");
    expect(row).toHaveTextContent("−11m wall · −3,976,810 tokens");
  });

  it("re-reads the measure for the window the person picks", async () => {
    wrap(<SavingsPanel projectId="core" />);
    await screen.findByTestId("savings-scorer");
    await userEvent.selectOptions(screen.getByTestId("savings-window"), "30");
    await waitFor(() => expect(harnessSavings).toHaveBeenCalledWith("core", { windowDays: 30 }));
  });

  it("says when no scorer is resolved, and an unserved measure is not a zero", async () => {
    harnessSavings.mockImplementationOnce(async () => payload({ scorers: [], calibration: null }));
    const { unmount } = wrap(<SavingsPanel projectId="core" />);
    expect(await screen.findByTestId("savings-empty")).toBeInTheDocument();
    expect(screen.getByTestId("savings-calibration-none")).toBeInTheDocument();
    unmount();

    harnessSavings.mockImplementationOnce(async () => { throw new Error("500"); });
    wrap(<SavingsPanel projectId="core" />);
    expect(await screen.findByTestId("savings-error")).toHaveTextContent("not a zero saving");
  });

  it("HarnessView renders the panel on the Performance tab", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/harness"]}>
          <ProjectProvider>
            <HarnessView />
          </ProjectProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(await screen.findByTestId("savings-panel")).toBeInTheDocument();
    expect(await screen.findByTestId("savings-scorer")).toBeInTheDocument();
  });
});

/** The GRPH-2467 savings report fields, as the server serves them. */
function report(): Partial<HarnessSavings> {
  return {
    prices: { table: "llm_meter.PRICES", version: "2026-11-01", basis: "list_price" },
    tokens_saved: { tokens: 1_250_000, partial: true },
    cost_saved: { usd: 41.5, partial: true, price_version: "2026-11-01", basis: "list_price" },
    weekly_tokens_saved: [
      { week: "2026-W48", this_week_so_far: false, tokens: 400_000, partial: false },
      { week: "2026-W49", this_week_so_far: false, tokens: null, reason: "holdout_too_small" },
      { week: "2026-W50", this_week_so_far: true, tokens: 200_000, partial: false },
    ],
    routing_saving: {
      status: "available", tokens: 1_250_000, seconds: 7200, usd: 41.5, price_version: "2026-11-01",
      cells: [{
        tier_requested: "cheap", routed_signed_off: 40, holdout_signed_off: 22,
        saving_tokens: 1_250_000, saving_seconds: 7200, saving_usd: 41.5, price_version: "2026-11-01",
      }],
      partial: true,
      cells_left_out: {
        count: 1, no_holdout: 1, holdout_too_small: 0,
        cells: [{ tier_requested: "frontier", reason: "no_holdout", routed_signed_off: 30, holdout_signed_off: 0 }],
      },
      tokens_partial: false, seconds_partial: false, usd_partial: false, floor: 20,
    },
    tokens_by_model_and_tier: {
      price_version: "2026-11-01", basis: "list_price",
      rows: [
        { tier_requested: "cheap", vendor: "anthropic", model: "haiku", attempts_finished: 50, tokens_attempts: 50,
          tokens_in: 900_000, tokens_out: 100_000, tokens: 1_000_000, tokens_partial: false, usd: 1.4 },
        { tier_requested: "cheap", vendor: "local", model: "qwen", attempts_finished: 5, tokens_attempts: 0,
          tokens_in: null, tokens_out: null, tokens: null, tokens_partial: true, tokens_reason: "not_reported",
          usd: null, usd_reason: "tokens_not_reported" },
      ],
    },
    created_to_done_by_week: [
      { week: "2026-W49", this_week_so_far: false, partial_from: "2026-12-06", items_created: 6, items_done: 4, created_to_done_count: 4,
        created_to_done_seconds: 4 * 7200, mean_seconds: 7200 },
      { week: "2026-W50", this_week_so_far: true, items_created: 2, items_done: 0, created_to_done_count: 0,
        created_to_done_seconds: null, mean_seconds: null, reason: "none_done" },
    ],
  };
}

describe("Savings report panels (GRPH-P126)", () => {
  it("marks a week the window's start cuts as partial, never a bare week label (GRPH-2481)", async () => {
    wrap(<SavingsPanel projectId="core" />);
    const rows = await screen.findAllByTestId("savings-created-to-done-row");
    expect(within(rows[0]).getByTestId("savings-week-partial")).toHaveTextContent("(from Dec 6)");
    expect(within(rows[1]).queryByTestId("savings-week-partial")).toBeNull();
  });

  beforeEach(() => {
    harnessSavings.mockReset();
    harnessSavings.mockImplementation(async () => payload(report()));
  });

  it("leads with tokens saved, cost saved at list prices with the price version, and the weekly trend", async () => {
    wrap(<SavingsPanel projectId="core" />);
    const tok = await screen.findByTestId("savings-tokens-saved");
    expect(within(tok).getByTestId("savings-tokens-saved-value")).toHaveTextContent("1,250,000");
    expect(within(tok).getByTestId("savings-tokens-saved-partial")).toBeInTheDocument();
    const cost = screen.getByTestId("savings-cost-saved");
    expect(cost).toHaveTextContent("COST SAVED AT LIST PRICES");
    expect(within(cost).getByTestId("savings-cost-saved-value")).toHaveTextContent("$41.50");
    expect(within(cost).getByTestId("savings-price-version")).toHaveTextContent("list prices · price table 2026-11-01");
    expect(screen.getByTestId("savings-weekly")).toBeInTheDocument();
    // The calibration figures stay where they were.
    expect(screen.getByTestId("savings-calibration")).toBeInTheDocument();
    expect(screen.getByTestId("savings-scorer")).toBeInTheDocument();
  });

  it("draws a week with no figure as a hollow slot titled with its reason, never a zero bar", async () => {
    wrap(<SavingsPanel projectId="core" />);
    await screen.findByTestId("savings-weekly");
    const bars = screen.getAllByTestId("savings-week-bar");
    expect(bars.map((b) => b.dataset.week)).toEqual(["2026-W48", "2026-W50"]);
    expect(bars[0]).toHaveStyle({ height: "100%" });
    expect(bars[1]).toHaveStyle({ height: "50%" });
    expect(bars[1]).toHaveAttribute("title", "2026-W50 (this week so far): 200,000 tokens");
    const missing = screen.getAllByTestId("savings-week-missing");
    expect(missing).toHaveLength(1);
    expect(missing[0]).toHaveAttribute("data-week", "2026-W49");
    expect(missing[0]).toHaveAttribute("title", "2026-W49: no figure — fewer sign-offs than the floor in a group");
    expect(missing[0].className).toContain("border-dashed");
    expect(missing[0]).not.toHaveAttribute("data-tokens");
  });

  it("lists per-tier cells, the left-out cells with their reasons, tokens by model and tier, and created to done", async () => {
    wrap(<SavingsPanel projectId="core" />);
    const cell = await screen.findByTestId("savings-tier-cell");
    expect(cell).toHaveAttribute("data-tier", "cheap");
    expect(cell).toHaveTextContent("40 / 22");
    expect(cell).toHaveTextContent("1,250,000");
    expect(within(cell).getByTestId("savings-tier-cell-usd")).toHaveTextContent("$41.50");

    const left = screen.getByTestId("savings-left-out-cell");
    expect(left).toHaveAttribute("data-reason", "no_holdout");
    expect(left).toHaveTextContent("frontier — no holdout attempts to compare against · routed 30, holdout 0 signed off");
    expect(screen.getByTestId("savings-left-out")).toHaveTextContent("floor of 20");

    const rows = screen.getAllByTestId("savings-model-tier-row");
    expect(rows[0]).toHaveTextContent("anthropic haiku");
    expect(rows[0]).toHaveTextContent("1,000,000");
    expect(rows[0]).toHaveTextContent("$1.40");
    expect(rows[1]).toHaveTextContent("— tokens not reported");
    expect(rows[1]).not.toHaveTextContent("$0");
    expect(screen.getByTestId("savings-model-tier")).toHaveTextContent("price table 2026-11-01");

    const ctd = screen.getAllByTestId("savings-created-to-done-row");
    expect(ctd[0]).toHaveTextContent("2.0h over 4");
    expect(ctd[1]).toHaveTextContent("(so far)");
    expect(ctd[1]).toHaveTextContent("— no item done this week");
  });

  it("shows unavailable headlines with their reason, and every cell left out when none qualifies", async () => {
    harnessSavings.mockImplementation(async () => payload({
      ...report(),
      tokens_saved: { tokens: null, reason: "no_holdout" },
      cost_saved: { usd: null, reason: "no_holdout", price_version: "2026-11-01", basis: "list_price" },
      routing_saving: {
        status: "unavailable", reason: "no_holdout", floor: 20,
        cells: [
          { tier_requested: "cheap", reason: "no_holdout", routed_signed_off: 12, holdout_signed_off: 0 },
          { tier_requested: "frontier", reason: "no_holdout", routed_signed_off: 8, holdout_signed_off: 0 },
        ],
      },
    }));
    wrap(<SavingsPanel projectId="core" />);
    expect(await screen.findByTestId("savings-tokens-saved-unavailable")).toHaveTextContent(
      "unavailable — no holdout attempts to compare against",
    );
    expect(screen.queryByTestId("savings-tokens-saved-value")).toBeNull();
    expect(screen.getByTestId("savings-cost-saved-unavailable")).toBeInTheDocument();
    expect(screen.getByTestId("savings-price-version")).toHaveTextContent("2026-11-01");
    expect(screen.queryByTestId("savings-tier-cells")).toBeNull();
    expect(screen.getAllByTestId("savings-left-out-cell").map((c) => c.dataset.tier)).toEqual(["cheap", "frontier"]);
  });

  it("renders no report panels for a server that does not serve the report", async () => {
    harnessSavings.mockImplementation(async () => payload());
    wrap(<SavingsPanel projectId="core" />);
    await screen.findByTestId("savings-scorer");
    expect(screen.queryByTestId("savings-report")).toBeNull();
  });
});

describe("helpers", () => {
  it("states money and reasons without inventing a zero", () => {
    expect(usd(null)).toBe("—");
    expect(usd(-3.5)).toBe("−$3.50");
    expect(reasonText("holdout_too_small")).toBe("fewer sign-offs than the floor in a group");
    expect(reasonText("something_new")).toBe("something new");
  });

  it("formats durations and keeps null as unreported", () => {
    expect(duration(null)).toBe("—");
    expect(duration(45)).toBe("45s");
    expect(duration(-120)).toBe("−2m");
    expect(duration(5400)).toBe("1.5h");
  });

  it("flattens the stored s0 into figures", () => {
    expect(calibrationFigures(null)).toEqual([]);
    expect(calibrationFigures({ pass: false, metrics: { auc: 0.6 }, abstain_band: [0.2, 0.6] })).toEqual([
      { key: "gate", value: "failed" },
      { key: "auc", value: "0.6" },
    ]);
  });
});

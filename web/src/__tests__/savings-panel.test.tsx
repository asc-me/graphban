import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { HarnessView } from "@/features/harness/HarnessView";
import { SavingsPanel, calibrationFigures, duration } from "@/features/harness/SavingsPanel";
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

describe("helpers", () => {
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

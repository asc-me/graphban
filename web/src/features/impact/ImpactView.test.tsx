import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ImpactView } from "@/features/impact/ImpactView";
import { ProjectProvider } from "@/features/ProjectContext";
import type { ImpactReport } from "@/lib/types";

const cov = { deployments_reported: 1, weeks_reported: 3 };
const unavailable = (reason: string) => ({ status: "unavailable" as const, reason });
const ratio = (value: number, numerator: number, denominator: number) =>
  ({ status: "available" as const, value, numerator, denominator });

function report(over: Partial<ImpactReport> = {}): ImpactReport {
  return {
    range: { from: "2026-09-01", to: "2026-12-01" },
    coverage: { deployments_reporting_v2: 1, partial: false, has_v2: true },
    caught_before_merge: {
      status: "available", coverage: cov, refusals: 9, catches: 4, friction: 5, high_risk_catches: 2,
      unclassified_catches: 0, high_risk_partial: false,
      catches_per_100_signed_off: ratio(8, 4, 50),
      rule_gates: unavailable("no_rows_reported"), review: unavailable("no_rows_reported"), per_rule: [],
    },
    rule_effect: { status: "available", floor: 20, weeks: 26, window: { from: "2026-06-15", to: "2026-12-13" }, rules: [
      { rule_id: "R1", status: "not_enough_data", floor: 20, observing: null, enforcing: null },
    ] },
    fixed_without_you: {
      status: "available", coverage: cov, fixes_merged: 7, fixes_found_by_fleet: 3, fixes_refixed: 1,
      blocking_fixes_closed: 0, found_by_fleet_pct: ratio(43, 3, 7), stuck_pct: ratio(86, 6, 7),
      mean_seconds_blocked: unavailable("no_blocking_fixes"), tokens_per_fix: ratio(1000, 7000, 7),
      share_of_signed_off_pct: unavailable("no_signed_off_items"), person_time: unavailable("person_time_not_available"),
    },
    delivery: unavailable("no_rows_reported"),
    human_attention: {
      status: "available", coverage: cov,
      decisions_per_100_signed_off: ratio(12, 6, 50), mean_seconds_waited: unavailable("no_waits"),
    },
    ...over,
  };
}

const harnessImpact = vi.fn(async (..._a: unknown[]) => report());

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => [{ id: "core", name: "Core", tag: "GRPH" }]),
    harnessImpact: (...a: unknown[]) => harnessImpact(...a),
  },
}));

function show() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/impact"]}>
        <ProjectProvider>
          <ImpactView />
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => harnessImpact.mockClear());

// The registration, read from App.tsx's source as self-host-routes.test.tsx does: a render of
// the view cannot show whether the app routes to it.
const APP = Object.values(import.meta.glob("../../App.tsx", { query: "?raw", import: "default", eager: true }) as Record<string, string>)[0];

describe("Impact route", () => {
  it("is a project view at /impact, the path the left navigation links to", () => {
    expect(APP).toContain('["impact", <ImpactView />]');
  });
});

describe("ImpactView", () => {
  it("renders the five groups, each with its coverage", async () => {
    show();
    for (const id of ["caught", "rule-effect", "fixed", "delivery", "attention"]) {
      expect(await screen.findByTestId(`impact-${id}`)).toBeInTheDocument();
    }
    expect(screen.getByTestId("impact-caught-coverage")).toHaveTextContent("3 weeks reported");
    const ruleCov = screen.getByTestId("impact-rule-effect-coverage");
    expect(ruleCov).toHaveTextContent("Window: the last 26 weeks, 2026-06-15 to 2026-12-13; the range does not apply");
    expect(ruleCov).not.toHaveTextContent("no weeks reported");
    expect(screen.getByTestId("impact-caught-catches")).toHaveTextContent("4");
  });

  it("says why a group or figure is unavailable, in words, never as 0", async () => {
    show();
    expect(await screen.findByTestId("impact-delivery-unavailable")).toHaveTextContent(
      "not available: nothing was reported in this range");
    const blocked = screen.getByTestId("impact-fixed-blocked");
    expect(blocked).toHaveTextContent("not available: no blocking fixes were closed in this range");
    expect(blocked.textContent).not.toMatch(/\b0\b/);
    expect(screen.getByTestId("impact-attention-waited")).toHaveTextContent("nothing waited on a person");
  });

  it("an unavailable rule effect says why and claims no window", async () => {
    harnessImpact.mockResolvedValueOnce(report({ rule_effect: unavailable("no_rows_reported") }));
    show();
    expect(await screen.findByTestId("impact-rule-effect-unavailable")).toHaveTextContent(
      "not available: nothing was reported in this range");
    const cov = screen.getByTestId("impact-rule-effect-coverage");
    expect(cov).toHaveTextContent("Coverage: not available");
    expect(cov).not.toHaveTextContent("Window");
  });

  it("an unavailable group whose rows exist does not claim that no weeks were reported", async () => {
    harnessImpact.mockResolvedValueOnce(report({ delivery: unavailable("buckets_partially_reported") }));
    show();
    expect(await screen.findByTestId("impact-delivery-unavailable")).toHaveTextContent(
      "not available: delivery times were reported for only some weeks");
    const cov = screen.getByTestId("impact-delivery-coverage");
    expect(cov).toHaveTextContent("Coverage: not available");
    expect(cov).not.toHaveTextContent("no weeks reported");
    expect(cov.textContent).not.toMatch(/\b0\b/);
  });

  it("shows an unreported count in words, not as 0", async () => {
    harnessImpact.mockResolvedValueOnce(report({
      caught_before_merge: { ...(report().caught_before_merge as any), friction: null },
    }));
    show();
    const el = await screen.findByTestId("impact-caught-friction");
    expect(el).toHaveTextContent("not available: not reported");
    expect(el.querySelector("dd")!.textContent).not.toMatch(/^\s*0\s*$/);
  });

  it("changing the range refetches", async () => {
    show();
    await screen.findByTestId("impact-caught");
    expect(harnessImpact).toHaveBeenCalledTimes(1);
    expect(harnessImpact.mock.calls[0][1]).toEqual({ days: 90 });
    await userEvent.selectOptions(screen.getByLabelText("Range"), "30");
    await waitFor(() => expect(harnessImpact).toHaveBeenCalledTimes(2));
    expect(harnessImpact.mock.calls[1][1]).toEqual({ days: 30 });
  });
});

describe("ImpactView ratio pairs", () => {
  it("prints a duration numerator as a duration, never raw seconds", async () => {
    harnessImpact.mockResolvedValueOnce(report({
      fixed_without_you: { ...(report().fixed_without_you as any), mean_seconds_blocked: ratio(4423, 256527, 58) },
    }));
    show();
    const row = await screen.findByTestId("impact-fixed-blocked");
    expect(row.textContent).not.toContain("256527");
    expect(row.textContent).toContain("71.3h total over 58");
  });

  it("groups the numerator of a count ratio", async () => {
    harnessImpact.mockResolvedValueOnce(report({
      fixed_without_you: { ...(report().fixed_without_you as any), tokens_per_fix: ratio(1819460, 616796828, 339) },
    }));
    show();
    const row = await screen.findByTestId("impact-fixed-tokens");
    expect(row.textContent).toContain("616,796,828 of 339");
  });
});

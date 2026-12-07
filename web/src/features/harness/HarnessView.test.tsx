import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { HarnessView } from "@/features/harness/HarnessView";
import { ProjectProvider } from "@/features/ProjectContext";
import type { BenchRequest } from "@/lib/types";

function req(over: Partial<BenchRequest> = {}): BenchRequest {
  return {
    id: "r1", project_id: "core", requested_by: "u1", suite: "all", status: "queued",
    claimed_by: null, lease_expires_at: null, pairs: [], current: null, failure: "",
    created_at: "2026-12-01T10:00:00+00:00", started_at: null, finished_at: null, ...over,
  };
}

const harness = vi.fn(async () => ({
  project_id: "core", window_days: 90, versions: "current", floor: 5, skew_share: 0.8,
  generated_at: new Date().toISOString(), cells: [], below_floor_count: 0, unavailable: [{}],
}));
const benchRequest = vi.fn(async () => ({ request: null as BenchRequest | null }));
const createBenchRequest = vi.fn(async () => req());

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => [{ id: "core", name: "Core", tag: "GRPH" }]),
    harness: (...a: unknown[]) => harness(...(a as [])),
    harnessGuidance: vi.fn(async () => undefined),
    harnessRecommendations: vi.fn(async () => ({ cards: [] })),
    benchRequest: (...a: unknown[]) => benchRequest(...(a as [])),
    createBenchRequest: (...a: unknown[]) => createBenchRequest(...(a as [])),
  },
}));

vi.mock("@/lib/queries", async () => {
  const actual = await vi.importActual<typeof import("@/lib/queries")>("@/lib/queries");
  return { ...actual, useFleet: vi.fn(() => ({ data: { profile: null, policy: null }, refetch: vi.fn() })) };
});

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

describe("Benchmark harnesses", () => {
  beforeEach(() => {
    benchRequest.mockReset();
    createBenchRequest.mockClear();
  });

  it("posts a create when pressed", async () => {
    benchRequest.mockResolvedValue({ request: null });
    show();
    const user = userEvent.setup();
    await user.click(await screen.findByTestId("bench-button"));
    expect(createBenchRequest).toHaveBeenCalledTimes(1);
    expect(createBenchRequest).toHaveBeenCalledWith("core", "quick");
    expect(await screen.findByTestId("bench-status")).toHaveTextContent(/waiting for the line/i);
  });

  it("asks for the full suite only from the explicit Full button", async () => {
    benchRequest.mockResolvedValue({ request: null });
    show();
    const user = userEvent.setup();
    await user.click(await screen.findByTestId("bench-full-button"));
    expect(createBenchRequest).toHaveBeenCalledWith("core", "full");
  });

  it("labels a quick request quick", async () => {
    benchRequest.mockResolvedValue({ request: req({ suite: "quick" }) });
    show();
    expect(await screen.findByTestId("bench-mode")).toHaveTextContent("quick");
  });

  it("reads waiting for an idle drain between tasks, with the time since the last post", async () => {
    benchRequest.mockResolvedValue({
      request: req({
        status: "running", current: null, last_task_at: new Date(Date.now() - 125_000).toISOString(),
        pairs: [{ vendor: "claude", model: "sonnet", state: "pending", baseline_id: null, failure: "", skip_reason: "" }],
      }),
    });
    show();
    expect(await screen.findByTestId("bench-status")).toHaveTextContent(
      /waiting for an idle drain — last task posted 2m ago/i);
  });

  it.each([
    ["20 seconds ago", -20_000],
    ["in the future", 90_000],
  ])("reads last task posted just now for a last_task_at %s", async (_label, offset) => {
    benchRequest.mockResolvedValue({
      request: req({
        status: "running", current: null, last_task_at: new Date(Date.now() + offset).toISOString(),
        pairs: [{ vendor: "claude", model: "sonnet", state: "pending", baseline_id: null, failure: "", skip_reason: "" }],
      }),
    });
    show();
    expect(await screen.findByTestId("bench-status")).toHaveTextContent(
      /waiting for an idle drain — last task posted just now\./i);
  });

  it("names the status and current pair of an open request and does not create another", async () => {
    benchRequest.mockResolvedValue({
      request: req({
        status: "running", current: { vendor: "claude", model: "sonnet" },
        pairs: [{ vendor: "claude", model: "sonnet", state: "running", baseline_id: null, failure: "", skip_reason: "" }],
      }),
    });
    show();
    expect(await screen.findByTestId("bench-status")).toHaveTextContent(/running claude:sonnet/i);
    const button = screen.getByTestId("bench-button");
    expect(button).toBeDisabled();
    await userEvent.setup().click(button);
    expect(createBenchRequest).not.toHaveBeenCalled();
  });

  it("lists each pair of a done request with its baseline or skip reason", async () => {
    benchRequest.mockResolvedValue({
      request: req({
        status: "done", finished_at: "2026-12-01T11:00:00+00:00",
        pairs: [
          { vendor: "claude", model: "sonnet", state: "done", baseline_id: "bl-9", failure: "", skip_reason: "" },
          { vendor: "codex", model: "gpt", state: "skipped", baseline_id: null, failure: "", skip_reason: "not signed in" },
          { vendor: "gbagent", model: "qwen", state: "failed", baseline_id: null, failure: "timed out", skip_reason: "" },
        ],
      }),
    });
    show();
    const pairs = await screen.findAllByTestId("bench-pair");
    expect(pairs).toHaveLength(3);
    expect(pairs[0]).toHaveTextContent("baseline bl-9");
    expect(pairs[1]).toHaveTextContent("skipped: not signed in");
    expect(pairs[2]).toHaveTextContent("failed: timed out");
    expect(screen.getByTestId("bench-status")).toHaveTextContent(/finished \d+[smhd] ago/);
    expect(screen.getByTestId("bench-button")).toBeEnabled();
  });

  it("shows a pair whose every task never registered as not measured with the first reason (GRPH-2277)", async () => {
    const task = (task_id: string, outcome: string, detail: string) => ({
      task_id, state: "done" as const, outcome, detail, claimed_by: null,
      lease_expires_at: null, drain: null, binary_version: "",
    });
    benchRequest.mockResolvedValue({
      request: req({
        status: "done", suite: "quick", finished_at: "2026-12-01T11:00:00+00:00",
        pairs: [
          {
            vendor: "cursor", model: "composer-2.5", state: "done", baseline_id: "bnb_ab471cd57ae3",
            failure: "", skip_reason: "",
            tasks: [
              task("t1", "never_registered", ""),
              task("t2", "never_registered", "cursor-agent: not logged in"),
              task("t3", "harness_error", "bench run exited 1: other"),
            ],
          },
          {
            vendor: "claude", model: "sonnet", state: "done", baseline_id: "bl-9",
            failure: "", skip_reason: "",
            tasks: [task("t1", "never_registered", "flake"), task("t2", "check_green", "")],
          },
        ],
      }),
    });
    show();
    const pairs = await screen.findAllByTestId("bench-pair");
    expect(pairs[0]).toHaveTextContent(
      "cursor:composer-2.5 — 3 of 3 tasks · 2 never_registered · 1 harness_error · not measured: cursor-agent: not logged in",
    );
    expect(pairs[0]).not.toHaveTextContent(/baseline bnb_/);
    expect(pairs[1]).toHaveTextContent("claude:sonnet — baseline bl-9 · 2 of 2 tasks");
    expect(pairs[1]).not.toHaveTextContent(/not measured/);
  });

  it("renders the finished time relative, keeping the raw stamp only in the title (GRPH-2270)", async () => {
    const finished = new Date(Date.now() - 5 * 60_000).toISOString().replace("Z", "+00:00");
    benchRequest.mockResolvedValue({ request: req({ status: "done", finished_at: finished }) });
    show();
    const line = await screen.findByTestId("bench-finished");
    expect(line).toHaveTextContent("finished 5m ago");
    expect(line).toHaveAttribute("title", finished);
    const text = screen.getByTestId("bench-status").textContent ?? "";
    expect(text).not.toMatch(/\d{4}-\d{2}-\d{2}T\d{2}/);
    expect(text).not.toContain("+00:00");
  });
});

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ProjectProvider } from "@/features/ProjectContext";
import { RunDetailView } from "@/features/runs/RunDetail";
import { api } from "@/lib/api";
import type { RunDetail } from "@/lib/types";

const project = {
  id: "core", tag: "CORE", name: "Core", accent: "#c6f24e", visibility: "private",
  description: "", share_global_memory: false, auto_extract: true, mcp_enabled: true,
  embed_model: "", credential_id: null, model_override: "",
  memory_auto_reject: true, memory_write_mode: "review", memory_llm_judge: false,
  agent_adjudication: false, allow_self_review: false,
};

const names = ["orphaned_branches", "unsigned_reviews", "red_ci", "offline_agents"];
const detail = (over: Partial<RunDetail> = {}): RunDetail => ({
  run: {
    id: "run_1", name: "wave-15", scope: "prd:P1", scope_kind: "prd", scope_id: "P1", machine: "m",
    started_at: "2026-12-04T10:00:00Z", closed_at: null, outcome: "drained", exit_reason: "x",
    items_built: 1, items_reviewed: 1, items_bounced: 0, items_merged: 1, pr_count: 1, tokens: 1,
  },
  timeline: { events: [{ ts: "2026-12-04T10:05:00Z", kind: "claim", agent_id: "A1", item: "GRPH-1" }], call_detail: "available", note: null },
  children: [{ id: "a", item_id: "GRPH-1", vendor: "anthropic", model: "sonnet", wall_seconds: 90, outcome: "signed_off" }],
  left_behind: {
    checks: names.map((name) => ({ name, state: "nothing" as const, found: [], result: "ran, found nothing" })),
    nothing_left_behind: true,
  },
  call_detail_retention_days: 7,
  ...over,
});

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => [project]),
    config: vi.fn(async () => ({ hosted_mode: false, signup_mode: "closed" })),
    runDetail: vi.fn(),
  },
}));

function renderDetail() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/runs/run_1"]}>
        <ProjectProvider>
          <Routes><Route path="/runs/:runId" element={<RunDetailView />} /></Routes>
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("RunDetailView", () => {
  beforeEach(() => { vi.clearAllMocks(); });
  afterEach(() => cleanup());

  it("shows timeline, children and nothing-left-behind when every check ran clean", async () => {
    vi.mocked(api.runDetail).mockResolvedValue(detail());
    renderDetail();
    expect(await screen.findByText(/claim GRPH-1/)).toBeTruthy();
    expect(screen.getByText("anthropic")).toBeTruthy();
    expect(screen.getByText("90s")).toBeTruthy();
    expect(screen.getByText("Nothing left behind")).toBeTruthy();
  });

  it("names what each event did: a claim, a sign-off and a bounce read as their action", async () => {
    vi.mocked(api.runDetail).mockResolvedValue(detail({
      timeline: { call_detail: "available", note: null, events: [
        { ts: "2026-12-04T10:01:00Z", kind: "claim", action: "claimed", agent_id: "A1", item: "GRPH-2190" },
        { ts: "2026-12-04T10:02:00Z", kind: "review", action: "claimed for review", agent_id: "A2", item: "GRPH-2191" },
        { ts: "2026-12-04T10:03:00Z", kind: "review", action: "signed off", agent_id: "A2", item: "GRPH-2192" },
        { ts: "2026-12-04T10:04:00Z", kind: "bounce", action: "bounced", agent_id: "A3", item: "GRPH-2193" },
      ] },
    }));
    renderDetail();
    expect(await screen.findByText(/— claimed GRPH-2190 \(A1\)/)).toBeTruthy();
    expect(screen.getByText(/— claimed for review GRPH-2191 \(A2\)/)).toBeTruthy();
    expect(screen.getByText(/— signed off GRPH-2192 \(A2\)/)).toBeTruthy();
    expect(screen.getByText(/— bounced GRPH-2193 \(A3\)/)).toBeTruthy();
    expect(screen.queryByText(/— review GRPH-/)).toBeNull();
  });

  it("reads 'call detail expired', not an empty timeline", async () => {
    vi.mocked(api.runDetail).mockResolvedValue(detail({
      timeline: { events: [], call_detail: "call detail expired", note: "call detail expired" },
    }));
    renderDetail();
    expect(await screen.findByText("call detail expired")).toBeTruthy();
  });

  it("a check that could not run is shown with its reason and never as nothing left behind", async () => {
    const d = detail();
    d.left_behind = {
      nothing_left_behind: false,
      checks: [{ name: "red_ci", state: "could_not_run", found: [], result: "could not run: CI pull refused (403)" },
        ...names.filter((n) => n !== "red_ci").map((name) => ({ name, state: "nothing" as const, found: [], result: "ran, found nothing" }))],
    };
    vi.mocked(api.runDetail).mockResolvedValue(d);
    renderDetail();
    expect(await screen.findByText(/could not run: CI pull refused \(403\)/)).toBeTruthy();
    expect(screen.queryByText("Nothing left behind")).toBeNull();
  });
});

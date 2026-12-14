import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ProjectProvider } from "@/features/ProjectContext";
import { RunsView } from "@/features/runs/RunsView";
import { api } from "@/lib/api";
import type { RunRow, RunsReport } from "@/lib/types";

const project = {
  id: "core", tag: "CORE", name: "Core", accent: "#c6f24e", visibility: "private",
  description: "", share_global_memory: false, auto_extract: true, mcp_enabled: true,
  embed_model: "", credential_id: null, model_override: "",
  memory_auto_reject: true, memory_write_mode: "review", memory_llm_judge: false,
  agent_adjudication: false, allow_self_review: false,
};

const row = (over: Partial<RunRow> = {}): RunRow => ({
  id: "run_1", name: "wave-15", scope: "prd:GRPH-P112", scope_kind: "prd", scope_id: "GRPH-P112",
  machine: "mac-1", started_at: "2026-12-04T10:00:00Z", closed_at: "2026-12-04T11:00:00Z",
  outcome: "drained", exit_reason: "all items done", items_built: 3, items_reviewed: 2,
  items_bounced: 1, items_merged: 2, pr_count: 3, tokens: 12345, ...over,
});
const report = (runs: RunRow[]): RunsReport => ({
  runs, total: runs.length, machines: ["mac-1"], scopes: ["prd:GRPH-P112"],
  retention_days: 90, call_detail_retention_days: 7,
});

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => [project]),
    config: vi.fn(async () => ({ hosted_mode: false, signup_mode: "closed" })),
    runs: vi.fn(),
  },
}));

function renderRuns(url = "/runs") {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[url]}>
        <ProjectProvider>
          <Routes><Route path="/runs" element={<RunsView />} /></Routes>
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("RunsView", () => {
  beforeEach(() => { vi.clearAllMocks(); });
  afterEach(() => cleanup());

  it("marks the run Fleet linked to with ?run= as the current report (GRPH-2218)", async () => {
    vi.mocked(api.runs).mockResolvedValue(report([
      row({ id: "run_a", name: "drain-a", outcome: "running", closed_at: null }),
      row({ id: "run_b", name: "drain-b" }),
    ]));
    const { container } = renderRuns("/runs?run=run_a");
    await screen.findByText("drain-a");
    expect(container.querySelector('tr[data-run-id="run_a"]')).toHaveAttribute("aria-current", "true");
    expect(container.querySelector('tr[data-run-id="run_b"]')).not.toHaveAttribute("aria-current");
  });

  it("lists a run with its outcome, machine and exit reason", async () => {
    vi.mocked(api.runs).mockResolvedValue(report([row()]));
    renderRuns();
    expect(await screen.findByText("wave-15")).toBeTruthy();
    expect(screen.getAllByText("mac-1").length).toBeGreaterThan(0);
    expect(screen.getByText("all items done")).toBeTruthy();
    expect(screen.getByText("12,345")).toBeTruthy();
  });

  it("renders an error state, not an empty list, when the read fails", async () => {
    vi.mocked(api.runs).mockRejectedValue(new Error("boom"));
    renderRuns();
    expect(await screen.findByRole("alert")).toBeTruthy();
    expect(screen.getByText("Runs unavailable")).toBeTruthy();
    expect(screen.queryByText("No runs")).toBeNull();
  });

  it("passes the chosen filter to the server", async () => {
    vi.mocked(api.runs).mockResolvedValue(report([row()]));
    renderRuns();
    await screen.findByText("wave-15");
    fireEvent.change(screen.getByLabelText("Machine"), { target: { value: "mac-1" } });
    await waitFor(() =>
      expect(vi.mocked(api.runs).mock.calls.some((c) => c[1]?.machine === "mac-1")).toBe(true));
  });

  // GRPH-2241: since the idle-window close every closed run reads `idle` or `exited`.
  it.each(["idle", "exited"])("offers %s and shows exactly the runs with that outcome", async (pick) => {
    const all = [
      row({ id: "run_i", name: "drain-idle", outcome: "idle" }),
      row({ id: "run_e", name: "drain-exited", outcome: "exited" }),
      row({ id: "run_d", name: "drain-drained", outcome: "drained" }),
    ];
    vi.mocked(api.runs).mockImplementation(async (_p, f = {}) =>
      report(f.outcome ? all.filter((r) => r.outcome === f.outcome) : all));
    const { container } = renderRuns();
    await screen.findByText("drain-drained");
    const select = screen.getByLabelText("Outcome") as HTMLSelectElement;
    const options = Array.from(select.options).map((o) => o.value);
    expect(options).toEqual(expect.arrayContaining(["idle", "exited", "drained"]));
    fireEvent.change(select, { target: { value: pick } });
    await waitFor(() => expect(container.querySelectorAll("tbody tr")).toHaveLength(1));
    expect(screen.getByText(`drain-${pick}`)).toBeTruthy();
  });

  it("offers an outcome a listed run carries even when the filter does not know it yet", async () => {
    vi.mocked(api.runs).mockResolvedValue(report([row({ outcome: "brand-new" })]));
    renderRuns();
    await screen.findByText("wave-15");
    const select = screen.getByLabelText("Outcome") as HTMLSelectElement;
    expect(Array.from(select.options).map((o) => o.value)).toContain("brand-new");
  });
});

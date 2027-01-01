import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ProjectProvider } from "@/features/ProjectContext";
import { MachinesPanel } from "@/features/settings/MachinesPanel";
import { api } from "@/lib/api";
import type { Machine } from "@/lib/types";

vi.mock("@/lib/api", () => ({
  api: {
    machines: vi.fn(),
    removeMachine: vi.fn(),
    projects: vi.fn(async () => []),
    fleetTierMap: vi.fn(),
    sessions: vi.fn(),
    revokeSession: vi.fn(),
  },
  hasSession: () => true,
  setActiveProjectId: vi.fn(),
}));

const base: Machine = {
  id: "mch_1", machine_id: "gbm_1", label: "laptop", os: "Darwin 25", gban_version: "0.1.0",
  gbfleet_version: "0.2.0", harnesses: ["claude"], state: "clean", fail_count: 0, projects: {},
  first_reported_at: new Date().toISOString(), last_reported_at: new Date().toISOString(),
};

function renderPanel(rows: Machine[]) {
  vi.mocked(api.machines).mockResolvedValue(rows);
  vi.mocked(api.removeMachine).mockResolvedValue(undefined as never);
  vi.mocked(api.sessions).mockResolvedValue([]);
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <ProjectProvider>
          <MachinesPanel />
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

afterEach(() => cleanup());

describe("Settings → Machines (GRPH-1442)", () => {
  it("shows one state per machine: clean, failed with the count, and a stale 'last seen'", async () => {
    const old = new Date(Date.now() - 40 * 86400_000).toISOString();
    renderPanel([
      base,
      { ...base, id: "mch_2", label: "ubuntu", state: "failed", fail_count: 2 },
      { ...base, id: "mch_3", label: "old-box", last_reported_at: old },
    ]);
    // One machine at a time: each is chosen from its tab.
    expect((await screen.findAllByText("✓ CLEAN")).length).toBe(1);
    await userEvent.click(screen.getByRole("tab", { name: /ubuntu/ }));
    const failed = screen.getByText("× REPORTED · 2 FAIL");
    expect(failed.className).toContain("text-danger");
    await userEvent.click(screen.getByRole("tab", { name: /old-box/ }));
    expect(screen.getByText(/^STALE · last seen /)).toBeTruthy();
    expect(screen.getByText(/^last seen /)).toBeTruthy();
  });

  it("a 16-day-old clean report reads STALE, not CLEAN; 1 hour ago is still CLEAN (GRPH-2150)", async () => {
    renderPanel([
      { ...base, id: "mch_old", label: "vicious-apogee", last_reported_at: new Date(Date.now() - 16 * 86400_000).toISOString() },
      { ...base, id: "mch_new", label: "fresh", last_reported_at: new Date(Date.now() - 3600_000).toISOString() },
    ]);
    const old = await screen.findByTestId("machine-row");
    expect(old).toHaveTextContent(/STALE · last seen /);
    expect(old.textContent).not.toContain("CLEAN");
    await userEvent.click(screen.getByRole("tab", { name: /fresh/ }));
    expect(screen.getByTestId("machine-row")).toHaveTextContent("✓ CLEAN");
  });

  it("an empty page names gban setup and gban doctor (GRPH-2766)", async () => {
    renderPanel([]);
    const empty = await screen.findByTestId("machines-empty");
    expect(empty).toHaveTextContent("NEVER REPORTED");
    expect(empty).toHaveTextContent("gban setup");
    expect(empty).toHaveTextContent("gban doctor");
    expect(screen.queryByTestId("machine-row")).toBeNull();
  });

  it("only never-reported rows read as the empty page, not a blank list (GRPH-2766)", async () => {
    renderPanel([{ ...base, id: "mch_never", label: "ghost", last_reported_at: "" }]);
    const empty = await screen.findByTestId("machines-empty");
    expect(empty).toHaveTextContent("gban setup");
    expect(empty).toHaveTextContent("gban doctor");
    expect(screen.queryByText("ghost")).toBeNull();
    expect(screen.queryByTestId("machine-row")).toBeNull();
  });

  it("a machine that has never reported is not listed (GRPH-2766)", async () => {
    renderPanel([
      base,
      { ...base, id: "mch_never", label: "ghost", last_reported_at: "" },
    ]);
    const rows = await screen.findAllByTestId("machine-row");
    expect(rows).toHaveLength(1);
    expect(rows[0]).toHaveTextContent("laptop");
    expect(screen.queryByText("ghost")).toBeNull();
    expect(screen.queryByTestId("machines-empty")).toBeNull();
  });

  it("two machines with the same label are two rows, and Remove calls the API", async () => {
    renderPanel([base, { ...base, id: "mch_9", machine_id: "gbm_9" }]);
    expect(await screen.findAllByRole("tab")).toHaveLength(2);
    await userEvent.click(screen.getAllByRole("tab")[1]);
    await userEvent.click(screen.getByRole("button", { name: "Remove laptop" }));
    await waitFor(() => expect(api.removeMachine).toHaveBeenCalledWith("mch_9"));
  });
});

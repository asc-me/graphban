import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { MachinesPanel } from "@/features/settings/MachinesPanel";
import { api } from "@/lib/api";
import type { Session } from "@/lib/types";

vi.mock("@/lib/api", () => ({
  api: { machines: vi.fn(), removeMachine: vi.fn(), sessions: vi.fn(), revokeSession: vi.fn() },
  hasSession: () => true,
}));

const now = new Date().toISOString();

const cli: Session = {
  id: "ses_cli", kind: "cli", machine_id: "gbm_1", machine: "laptop", label: "laptop",
  created_at: now, last_active_at: now, last_activity_at: now,
  revoked: false, revoked_at: null, live_keys: 2, state: "active", current: false,
};

const browser: Session = {
  ...cli, id: "ses_web", kind: "browser", machine_id: null, machine: null, label: "",
  live_keys: 0, current: true,
};

function renderSessions(rows: Session[]) {
  vi.mocked(api.machines).mockResolvedValue([]);
  vi.mocked(api.sessions).mockResolvedValue(rows);
  vi.mocked(api.revokeSession).mockResolvedValue(undefined as never);
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}><MachinesPanel /></QueryClientProvider>);
}

afterEach(() => cleanup());

describe("Settings → Sessions (GRPH-P137, GRPH-2719)", () => {
  it("lists each sign-in with machine, kind and the live keys under it", async () => {
    renderSessions([cli, browser]);
    const rows = await screen.findAllByTestId("session-row");
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent("laptop");
    expect(rows[0]).toHaveTextContent("cli");
    expect(rows[0]).toHaveTextContent("2");
    expect(rows[1]).toHaveTextContent("Browser");
    expect(rows[1]).toHaveTextContent("browser");
    expect(rows[1]).toHaveTextContent("(this device)");
    expect(rows[0].textContent).not.toContain("(this device)");
  });

  it("Sign out on a row revokes exactly that session", async () => {
    renderSessions([cli, browser]);
    await screen.findAllByTestId("session-row");
    await userEvent.click(screen.getByRole("button", { name: "Sign out laptop" }));
    await waitFor(() => expect(api.revokeSession).toHaveBeenCalledWith("ses_cli"));
    expect(api.revokeSession).toHaveBeenCalledTimes(1);
  });

  it("a revoked or idle-expired session reads its own state and cannot be signed out again", async () => {
    renderSessions([
      { ...cli, id: "ses_out", state: "revoked", revoked: true, revoked_at: now },
      { ...cli, id: "ses_idle", state: "expired" },
    ]);
    const rows = await screen.findAllByTestId("session-row");
    expect(rows[0]).toHaveTextContent("SIGNED OUT");
    expect(rows[1]).toHaveTextContent("EXPIRED · IDLE");
    const buttons = screen.getAllByRole("button", { name: "Sign out laptop" });
    expect(buttons[0]).toBeDisabled();
    expect(buttons[1]).toBeDisabled();
  });

  it("an empty list says no sign-ins recorded yet — not that everything is signed out", async () => {
    renderSessions([]);
    expect(await screen.findByTestId("sessions-empty")).toHaveTextContent("No sign-ins recorded yet");
  });
});

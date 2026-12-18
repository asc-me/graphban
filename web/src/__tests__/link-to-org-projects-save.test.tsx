/**
 * GRPH-2660: ③ Next turns the project list into a live sync list.
 *
 * Only rows that changed send a PUT. Local only rows leave the list. Each remaining row
 * shows its live status, read from `GET /api/sync/projects`. A failed row names its
 * reason with Retry and does not stop the others. A failed status read is "Status
 * unknown", never 0%.
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { LINK_FINISHED_KEY, LinkToOrgWizard, saveFailure } from "@/features/organization/LinkToOrgWizard";
import type { SyncProjectState, SyncStatus } from "@/lib/types";

const api = vi.hoisted(() => ({
  syncLinkStart: vi.fn(),
  syncLinkPoll: vi.fn(),
  syncCloudProjects: vi.fn(),
  syncSaveProjectMap: vi.fn(),
  syncPushAll: vi.fn(),
  putProjectSync: vi.fn(),
  retryParked: vi.fn(),
  projects: vi.fn(),
}));
vi.mock("@/lib/api", () => ({ api }));

const CORE_ID = "b1d36410-76d9-4c2e-9a51-0f3e2a7c1d01";

const proj = (id: string, name: string, extra: Partial<SyncProjectState> = {}): SyncProjectState => ({
  project_id: id, name, writable: true, sync_graph: true, total_nodes: 1, synced_nodes: 1,
  pending: 0, last_synced_at: null, status: "live", mapped: false, ...extra,
});

// core: mapped and stored at sync (unchanged, no PUT). north: create in org. west: chosen local.
const status: SyncStatus = {
  linked: true, source: "web", cloud_url: "https://c.dev", org: "Acme", credential_set: false,
  linked_at: null, signed_in: true, linked_email: "ann@acme.dev", state: "ok",
  projects: [
    proj("core", "Core", { mapped: true, cloud_project_id: CORE_ID, cloud_project_tag: "CORE", last_push_result: "ok" }),
    proj("north", "North"),
    proj("west", "West"),
  ],
};

const local = (id: string, level: "sync" | "digests" | "local", backfill: unknown) => ({
  project_id: id, sync_level: level, cloud_permission: "comments", backfill, queued: 0,
  parked: { count: 0, reasons: [] }, backlog_bytes: 0, backlog_full: false, held_by: null,
  last_push_at: null, last_push_result: null,
});

const cloudList = {
  status: "ok", projects: [{ id: CORE_ID, tag: "CORE", name: "Core project" }], mapping: [],
  local: [local("core", "sync", { total: 3, confirmed: 3, parked: 0, state: "done" }),
    local("north", "local", { state: "off" }), local("west", "local", { state: "off" })],
};

function wizard(props: Partial<React.ComponentProps<typeof LinkToOrgWizard>> = {}) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <LinkToOrgWizard status={status} initialStep={3} pollMs={15} {...props} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function deferred<T>() {
  let resolve!: (v: T) => void;
  let reject!: (e: unknown) => void;
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

const liveList = () => within(screen.getByRole("list", { name: "Syncing projects" }));

async function chooseWestLocal(user: ReturnType<typeof userEvent.setup>) {
  const box = await screen.findByLabelText("Cloud project for West");
  await user.selectOptions(box, "Local only");
}

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.removeItem(LINK_FINISHED_KEY);
  api.projects.mockResolvedValue([
    { id: "core", tag: "CORE", name: "Core" },
    { id: "north", tag: "NRTH", name: "North" },
    { id: "west", tag: "WEST", name: "West" },
  ]);
  api.syncCloudProjects.mockResolvedValue(cloudList);
  api.putProjectSync.mockResolvedValue({
    project: { backfill: { state: "running", seeding: true } },
    backfill: { state: "running", seeding: true, seeded: 0, skipped: 0, reason: null, owner_label: null },
  });
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("③ live sync list (GRPH-2660)", () => {
  it("saves only what changed; Local rows leave the list; rows go Creating → Queued → Sending → Synced", async () => {
    const user = userEvent.setup();
    const save = deferred<unknown>();
    api.putProjectSync.mockReturnValue(save.promise);
    wizard();
    await chooseWestLocal(user);
    await user.click(screen.getByRole("button", { name: "Next →" }));

    // The create row says what it is doing; the footer counts the saves in flight.
    expect(await liveList().findByText("Creating in Acme…")).toBeInTheDocument();
    const next = screen.getByRole("button", { name: "Next →" });
    expect(next).toBeDisabled();
    expect(next).toHaveAccessibleDescription("Saving 1 of 1…");
    // Only north changed. core is at its stored value; west was never mapped.
    expect(api.putProjectSync).toHaveBeenCalledTimes(1);
    expect(api.putProjectSync).toHaveBeenCalledWith("north", { sync_level: "sync", create_in_org: true });

    // The Local row is not in the live list; a note says so, and Show lists it read-only.
    expect(liveList().queryByText("WEST")).not.toBeInTheDocument();
    expect(screen.getByTestId("stay-local")).toHaveTextContent("1 project stays local · Show");
    await user.click(screen.getByRole("button", { name: "Show" }));
    const kept = within(screen.getByRole("list", { name: "Local projects (read-only)" }));
    expect(kept.getByText("WEST")).toBeInTheDocument();
    expect(kept.queryByRole("radio")).not.toBeInTheDocument();
    expect(kept.queryByRole("combobox")).not.toBeInTheDocument();

    // Saved, not yet read as sending: Queued.
    api.syncCloudProjects.mockResolvedValue({
      ...cloudList,
      local: [cloudList.local[0], local("north", "sync", { total: 2100, confirmed: 0, parked: 0, state: "running" })],
    });
    save.resolve({
      project: { backfill: { state: "running", seeding: true } },
      backfill: { state: "running", seeding: true, reason: null },
    });
    const north = () => document.querySelector('[data-live-row="north"]') as HTMLElement;
    await waitFor(() => expect(north()).toHaveTextContent("Queued"));
    expect(document.querySelector('[data-live-row="core"]')).toHaveTextContent("Synced");

    api.syncCloudProjects.mockResolvedValue({
      ...cloudList,
      local: [cloudList.local[0], local("north", "sync", { total: 2100, confirmed: 340, parked: 0, state: "running" })],
    });
    await waitFor(() => expect(north()).toHaveTextContent("Sending 340 of 2,100"));
    const bar = within(north()).getByRole("progressbar");
    expect(bar).toHaveAttribute("aria-valuenow", "16");

    // Every row saved: Continue, without waiting for the first full sync.
    const cont = screen.getByRole("button", { name: "Continue" });
    expect(cont).toBeEnabled();
    await user.click(cont);
    expect(await screen.findByRole("button", { name: "Push now" })).toBeInTheDocument();
  });

  it("a status read that fails shows Status unknown — no bar and never 0%", async () => {
    const user = userEvent.setup();
    wizard();
    await chooseWestLocal(user);
    api.syncCloudProjects.mockRejectedValue(new TypeError("Failed to fetch"));
    await user.click(screen.getByRole("button", { name: "Next →" }));
    const north = () => document.querySelector('[data-live-row="north"]') as HTMLElement;
    await waitFor(() => expect(north()).toHaveTextContent("Status unknown"));
    expect(document.querySelector('[data-live-row="core"]')).toHaveTextContent("Status unknown");
    const listText = screen.getByTestId("live-sync-list").textContent ?? "";
    expect(listText).not.toMatch(/0%|Sending 0/);
    expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
  });

  it("a failed row names its project's reason with Retry, and the other rows still save", async () => {
    const user = userEvent.setup();
    api.putProjectSync.mockImplementation((id: string) => (
      id === "north"
        ? Promise.reject(new TypeError("Failed to fetch"))
        : Promise.resolve({ project: {}, backfill: { state: "running", seeding: true, reason: null } })
    ));
    wizard();
    // west syncs too (create in org), so there are two saves and north's failure is one of them.
    await screen.findByLabelText("Cloud project for West");
    await user.click(screen.getByRole("button", { name: "Next →" }));
    const north = () => document.querySelector('[data-live-row="north"]') as HTMLElement;
    await waitFor(() => expect(north()).toHaveTextContent("This box didn't answer"));
    expect(screen.queryByText(/Failed to fetch/)).not.toBeInTheDocument();
    expect(api.putProjectSync).toHaveBeenCalledWith("west", { sync_level: "sync", create_in_org: true });
    await waitFor(() =>
      expect(document.querySelector('[data-live-row="west"]')).not.toHaveTextContent(/Saving|Creating/));
    const cont = screen.getByRole("button", { name: "Continue" });
    expect(cont).toBeDisabled();

    api.putProjectSync.mockResolvedValue({ project: {}, backfill: { state: "running", seeding: true, reason: null } });
    await user.click(within(north()).getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Continue" })).toBeEnabled());
  });

  it("a create the console never answered is a failed row, not a saved one", async () => {
    const user = userEvent.setup();
    api.putProjectSync.mockResolvedValue({
      project: { backfill: { state: "off" } },
      backfill: { state: "running", total: 2, confirmed: 0, parked: 0, seeded: 0, skipped: 0,
        reason: "could not reach the console: ConnectTimeout", owner_label: null },
    });
    wizard();
    await chooseWestLocal(user);
    await user.click(screen.getByRole("button", { name: "Next →" }));
    const north = () => document.querySelector('[data-live-row="north"]') as HTMLElement;
    await waitFor(() => expect(north()).toHaveTextContent("Console didn't answer"));
    expect(within(north()).getByRole("button", { name: "Retry" })).toBeInTheDocument();
  });

  it("Back from the live list returns to the editable list with the choices kept", async () => {
    const user = userEvent.setup();
    const save = deferred<unknown>();
    api.putProjectSync.mockReturnValue(save.promise);
    wizard();
    await chooseWestLocal(user);
    await user.click(screen.getByRole("button", { name: "Next →" }));
    expect(screen.getByRole("button", { name: "← Back" })).toBeDisabled();
    save.resolve({ project: {}, backfill: { state: "running", seeding: true, reason: null } });
    await waitFor(() => expect(screen.getByRole("button", { name: "← Back" })).toBeEnabled());
    await user.click(screen.getByRole("button", { name: "← Back" }));
    expect(screen.getByLabelText("Cloud project for West")).toHaveValue("");
    expect(screen.getByLabelText("Cloud project for North")).toHaveValue("create");
  });

  it("with motion allowed, a Local row animates out and is then gone", async () => {
    vi.stubGlobal("matchMedia", (q: string) => ({
      matches: false, media: q, addEventListener() {}, removeEventListener() {},
      addListener() {}, removeListener() {}, onchange: null, dispatchEvent: () => false,
    }));
    const user = userEvent.setup();
    wizard();
    await chooseWestLocal(user);
    await user.click(screen.getByRole("button", { name: "Next →" }));
    const west = document.querySelector('[data-live-row="west"]');
    expect(west).toHaveAttribute("data-leaving", "true");
    await waitFor(() => expect(document.querySelector('[data-live-row="west"]')).toBeNull());
  });

  it("names the failure for a person", () => {
    const taken = Object.assign(new Error(JSON.stringify({ detail: "tag_taken", owner_label: "Bea" })), { status: 409 });
    expect(saveFailure(taken, "GBC")).toBe("Tag GBC is owned by another box (Bea)");
    expect(saveFailure(new TypeError("Failed to fetch"), "GBC")).toBe("This box didn't answer");
    expect(saveFailure(new Error(JSON.stringify({ detail: "invalid sync level" })), "GBC")).toBe("invalid sync level");
  });
});

/**
 * GRPH-2659: each project's first-sync progress and health, read from the backfill the box
 * reports on `GET /api/sync/projects`.
 *
 * - CloudTag: a fifth state, `syncing` (lime ring + arc), amber when records are parked. A
 *   `done` or `refused` backfill falls back to the push-based rules.
 * - Settings → Sync: a bar and "N of M sent"; a parked project lists its reasons with Retry.
 * - Wizard ④: the same progress, polled, and a line once every chosen project is done.
 * - Linked panel: "Syncing 3 projects · 61% sent" / "All 5 projects synced · last push 14:32".
 * - Unknown stays unknown: no bar, no ring, no 0%.
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { backfillProgress, CloudTag, cloudTagFor } from "@/components/shell/CloudTag";
import { LinkedPanel, syncSummary } from "@/features/organization/LinkedPanel";
import { LinkToOrgWizard } from "@/features/organization/LinkToOrgWizard";
import { SyncLinkPanel } from "@/features/settings/SyncLinkPanel";
import type { LocalSyncProject, SyncProjectState, SyncStatus } from "@/lib/types";

const api = vi.hoisted(() => ({
  syncStatus: vi.fn(),
  syncOrg: vi.fn(),
  syncUnlink: vi.fn(),
  syncCloudProjects: vi.fn(),
  syncSaveProjectMap: vi.fn(),
  syncPushAll: vi.fn(),
  putProjectSync: vi.fn(),
  retryParked: vi.fn(),
  syncBudget: vi.fn(),
  putSyncBudget: vi.fn(),
  syncLinkStart: vi.fn(),
  syncLinkPoll: vi.fn(),
  syncSetGraph: vi.fn(),
  projects: vi.fn(),
}));
vi.mock("@/lib/api", () => ({ api }));

const proj = (id: string, extra: Partial<SyncProjectState> = {}): SyncProjectState => ({
  project_id: id, name: id, writable: true, sync_graph: true, total_nodes: 0, synced_nodes: 0,
  pending: 0, last_synced_at: null, status: "live", mapped: true, cloud_project_id: `c-${id}`,
  cloud_project_tag: id, last_push_result: null, ...extra,
});

const status = (projects: SyncProjectState[], extra: Partial<SyncStatus> = {}): SyncStatus => ({
  linked: true, source: "web", cloud_url: "https://console.example.com", org: "Acme",
  credential_set: true, linked_at: null, signed_in: true, state: "ok", can_link: true,
  projects, ...extra,
});

const RUNNING = { total: 2100, confirmed: 340, parked: 0, state: "running" as const };
const PARKED = { total: 2100, confirmed: 340, parked: 12, state: "parked" as const };
const DONE = { total: 50, confirmed: 50, parked: 0, state: "done" as const };
const REFUSED = { total: 0, confirmed: 0, parked: 0, state: "refused" as const };

const local = (
  id: string,
  backfill: LocalSyncProject["backfill"],
  extra: Partial<LocalSyncProject> = {},
): LocalSyncProject => ({
  project_id: id, sync_level: "sync", cloud_permission: "comments", backfill, queued: 0,
  parked: { count: 0, reasons: [] }, backlog_bytes: 0, backlog_full: false, held_by: null,
  last_push_at: null, last_push_result: null, ...extra,
});

const withQuery = (ui: React.ReactElement) => {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}><MemoryRouter>{ui}</MemoryRouter></QueryClientProvider>);
};

beforeEach(() => {
  vi.clearAllMocks();
  api.projects.mockResolvedValue([]);
  api.syncOrg.mockResolvedValue({ linked: true, can_unlink: true });
  api.syncBudget.mockResolvedValue({ bytes_per_min: 262144, requests_per_min: 30 });
  api.retryParked.mockResolvedValue({ retried: 12 });
});

describe("backfillProgress", () => {
  it("is null for unknown, off and a seed with no counts yet — never a 0% reading", () => {
    expect(backfillProgress(undefined)).toBeNull();
    expect(backfillProgress(local("a", { state: "off" }))).toBeNull();
    expect(backfillProgress(local("a", RUNNING, { sync_level: "digests" }))).toBeNull();
    expect(backfillProgress(local("a", { state: "running", seeding: true } as never))).toBeNull();
  });

  it("reads running, parked, done and refused", () => {
    expect(backfillProgress(local("a", RUNNING))).toMatchObject({ state: "running", fraction: 340 / 2100 });
    expect(backfillProgress(local("a", PARKED))).toMatchObject({ state: "parked", parked: 12 });
    expect(backfillProgress(local("a", DONE))).toMatchObject({ state: "done", fraction: 1 });
    expect(backfillProgress(local("a", REFUSED))).toMatchObject({ state: "refused" });
  });
});

describe("CloudTag syncing state", () => {
  const st = status([proj("core", { last_push_result: "ok", last_push_at: "2026-12-18T14:32:00Z" })]);

  it("running: syncing, a progress arc and 'First sync · 340 of 2,100 sent'", () => {
    const m = cloudTagFor("core", st, false, local("core", RUNNING))!;
    expect(m).toMatchObject({ state: "syncing", label: "☁ CORE", tooltip: "First sync · 340 of 2,100 sent" });
    expect(m.parked).toBeFalsy();
    expect(m.progress).toBeCloseTo(340 / 2100);
  });

  it("parked: amber with '12 records waiting · <reason>'", () => {
    const m = cloudTagFor("core", st, false, local("core", PARKED, { parked: { count: 12, reasons: ["retry_after"] } }))!;
    expect(m).toMatchObject({ state: "syncing", parked: true, tooltip: "12 records waiting · retry_after" });
  });

  it("done falls back to the push rules", () => {
    expect(cloudTagFor("core", st, false, local("core", DONE))!.state).toBe("synced");
  });

  it("a refused backfill falls back to the push rules and draws no progress", () => {
    const m = cloudTagFor("core", st, false, local("core", REFUSED))!;
    expect(m.state).toBe("synced");
    expect(m.progress).toBeUndefined();
  });

  it("unknown stays unknown: an unread backfill is the push tag; an unreachable link is unknown", () => {
    expect(cloudTagFor("core", st, false, undefined)!.state).toBe("synced");
    expect(cloudTagFor("core", st, true, local("core", RUNNING))).toMatchObject({ state: "unknown" });
  });

  it("a refused push wins over a running backfill", () => {
    const refused = status([proj("core", { last_push_result: "refused" })]);
    expect(cloudTagFor("core", refused, false, local("core", RUNNING))!.state).toBe("refused");
  });

  it("renders the ring with its arc for a box admin", async () => {
    api.syncStatus.mockResolvedValue(st);
    api.syncCloudProjects.mockResolvedValue({ status: "ok", projects: [], mapping: [], local: [local("core", RUNNING)] });
    withQuery(<CloudTag projectId="core" />);
    await waitFor(() => expect(screen.getByTestId("cloud-tag")).toHaveAttribute("data-state", "syncing"));
    const tag = screen.getByTestId("cloud-tag");
    expect(tag).toHaveTextContent("☁ CORE");
    expect(tag.querySelector("[data-dot]")).toHaveAttribute("data-progress", "16");
  });

  it("a failed project-sync read keeps the push tag — no ring, no 0%", async () => {
    api.syncStatus.mockResolvedValue(st);
    api.syncCloudProjects.mockRejectedValue(new Error("boom"));
    withQuery(<CloudTag projectId="core" />);
    await waitFor(() => expect(api.syncCloudProjects).toHaveBeenCalled());
    const tag = await screen.findByTestId("cloud-tag");
    await waitFor(() => expect(tag).toHaveAttribute("data-state", "synced"));
    expect(tag.querySelector("[data-progress]")).toBeNull();
  });
});

describe("Settings → Sync progress", () => {
  // Pushed once, so Settings opens on the panel rather than the wizard's ④.
  const st = status([proj("core", { name: "Core", cloud_project_tag: "CORE", last_push_result: "ok", last_push_at: "2026-12-18T14:32:00Z" })]);

  function renderSettings(rows: LocalSyncProject[]) {
    api.syncStatus.mockResolvedValue(st);
    api.syncCloudProjects.mockResolvedValue({
      status: "ok", projects: [], mapping: [{ local_project_id: "core", cloud_project_id: "c-core", cloud_project_tag: "CORE", last_push_result: null, last_push_reason: null }],
      local: rows,
    });
    return withQuery(<SyncLinkPanel />);
  }

  it("running: a bar and 'N of M sent'", async () => {
    renderSettings([local("core", RUNNING)]);
    const box = await screen.findByTestId("backfill-progress");
    expect(box).toHaveTextContent("340 of 2,100 sent");
    expect(within(box).getByRole("progressbar")).toHaveAttribute("aria-valuenow", "16");
    expect(screen.queryByTestId("backfill-parked")).toBeNull();
  });

  it("parked: lists its reasons and offers Retry", async () => {
    renderSettings([local("core", PARKED, { parked: { count: 12, reasons: ["contract", "retry_after"] } })]);
    const parked = await screen.findByTestId("backfill-parked");
    expect(parked).toHaveTextContent("12 records waiting · contract");
    expect(within(parked).getAllByRole("listitem").map((li) => li.textContent)).toEqual(["contract", "retry_after"]);
    expect(screen.getByRole("button", { name: "Retry now" })).toBeEnabled();
  });

  it("done, refused and unknown show no bar", async () => {
    renderSettings([local("core", DONE)]);
    await screen.findByTestId("project-sync");
    await screen.findByText(/50 of 50/);
    expect(screen.queryByTestId("backfill-progress")).toBeNull();
    expect(screen.queryByRole("progressbar")).toBeNull();
  });
});

describe("Linked panel summary", () => {
  const five = ["a", "b", "c", "d", "e"].map((id) => proj(id));

  it("syncing: 'Syncing 3 projects · 61% sent'", () => {
    const rows = [
      local("a", { total: 100, confirmed: 61, parked: 0, state: "running" }),
      local("b", { total: 100, confirmed: 61, parked: 0, state: "running" }),
      local("c", { total: 100, confirmed: 61, parked: 2, state: "parked" }),
      local("d", DONE), local("e", DONE),
    ];
    expect(syncSummary(status(five), rows)).toBe("Syncing 3 projects · 61% sent");
  });

  it("done: 'All 5 projects synced · last push HH:MM'", () => {
    const rows = five.map((p) => local(p.project_id, DONE, { last_push_at: "2026-12-18T14:32:00Z" }));
    expect(syncSummary(status(five), rows)).toMatch(/^All 5 projects synced · last push \d\d:\d\d$/);
  });

  it("unknown or refused: no line, never 0%", () => {
    expect(syncSummary(status(five), undefined)).toBeNull();
    expect(syncSummary(status([proj("a")]), [local("a", { state: "off" })])).toBeNull();
    expect(syncSummary(status([proj("a")]), [local("a", REFUSED)])).toBeNull();
  });

  it("draws the line for a box admin", async () => {
    api.syncCloudProjects.mockResolvedValue({
      status: "ok", projects: [], mapping: [], local: [local("a", { total: 10, confirmed: 5, parked: 0, state: "running" })],
    });
    withQuery(
      <LinkedPanel status={status([proj("a")])} onChooseProjects={() => {}} onSignIn={() => {}} onUnlink={() => {}} />,
    );
    expect(await screen.findByTestId("sync-summary")).toHaveTextContent("Syncing 1 project · 50% sent");
  });
});

describe("Wizard ④ live progress", () => {
  const st = status([proj("core", { name: "Core", cloud_project_tag: "CORE" })]);

  it("shows the progress, polls, and says when every chosen project is done", async () => {
    // Later reads wait on `release`, so the running row is still on screen when it is checked.
    let release: () => void = () => {};
    const gate = new Promise<void>((r) => { release = r; });
    const done = { status: "ok", projects: [], mapping: [], local: [local("core", { ...RUNNING, confirmed: 2100, state: "done" })] };
    api.syncCloudProjects
      .mockResolvedValueOnce({ status: "ok", projects: [], mapping: [], local: [local("core", RUNNING)] })
      .mockImplementation(() => gate.then(() => done));
    withQuery(<LinkToOrgWizard status={st} initialStep={4} pollMs={20} />);
    const row = await screen.findByText("340 of 2,100 sent");
    expect(row.closest("[data-push-progress]")).toHaveAttribute("data-push-progress", "running");
    expect(screen.queryByTestId("push-all-sent")).toBeNull();
    release();
    expect(await screen.findByTestId("push-all-sent")).toHaveTextContent("The chosen project is synced.");
    expect(screen.getByText(/First sync done · 2,100 of 2,100 sent/)).toBeInTheDocument();
  });

  it("a failed read is unknown — no bar, no 0%", async () => {
    api.syncCloudProjects.mockRejectedValue(new Error("down"));
    withQuery(<LinkToOrgWizard status={st} initialStep={4} pollMs={20} />);
    expect(await screen.findByText("Sync status unknown")).toBeInTheDocument();
    expect(screen.queryByRole("progressbar")).toBeNull();
    expect(screen.queryByText(/0%|0 of/)).toBeNull();
    expect(screen.queryByTestId("push-all-sent")).toBeNull();
  });
});

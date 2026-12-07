import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ProjectProvider } from "@/features/ProjectContext";
import { SpecsLibraryView } from "@/features/prds/SpecsLibraryView";
import type { PublicationFact, PublishDestination, SpecLibrary, SyncStorageStatus } from "@/lib/api";

// GRPH-1765: the publication panel on Specs — destination, publishing, credential, last result.
// The Specs route (App.tsx `prds`) mounts SpecsLibraryView, so that is the screen rendered here.

const now = new Date().toISOString();
const library = (): SpecLibrary => ({
  prds: [{
    id: "P-1", title: "Spec P-1", version: "v1", status: "approved", content_hash: "sha256:aaaa",
    baseline_hash: "sha256:aaaa", baseline_version: "v1", sync_state: "in_sync", conflict: null,
  }],
  preamble: null,
  documents: [],
  conflict_ids: [],
});

function destination(over: Partial<PublishDestination> = {}): PublishDestination {
  return {
    state: "configured",
    source: "local",
    url: "",
    path: "/srv/policy",
    branch: "policy",
    previous: null,
    missing: null,
    editable: true,
    publishing: true,
    pull: { state: null, reason: "" },
    code_remote_match: { checked: true, projects: [] },
    ...over,
  };
}

function publication(over: Partial<PublicationFact> = {}): PublicationFact {
  return {
    destination: destination(),
    publishing: { on: true, changed_by: "box_admin", can_change: true, linked: false },
    credential: { set: true, mode: "file" },
    last: { result: "not_run", reason: "", at: null },
    last_published: null,
    ...over,
  };
}

const conflictReport = {
  folder: "/drive/core", prds_dir: "/drive/core/PRDs", exported: [], imported: [], updated_db: [],
  updated_file: [], conflicts: ["P-1"], export_status: "ok" as const, in_sync: 0,
  conflict_details: [{ prd_id: "P-1", status: "approved", ledger_hash: "aaa", file_hash: "bbb",
    file_name: "P-1 — Spec.md", byte_length: 10, path: "PRDs/P-1 — Spec.md" }],
  read_failures: [],
};

function status(pub: PublicationFact | undefined, over: Partial<SyncStorageStatus> = {}): SyncStorageStatus {
  return {
    folder: { path: "/drive", configured: true, ok: true, writable: true, error: "", project_path: "/drive/core" },
    blob_dir: { path: "/data/sync/blobs", configured: false, ok: true, writable: true, error: "" },
    index: { available: true, reason: "", chunks: 4, mode: "vector" },
    destination: pub?.destination ?? destination(),
    publication: pub,
    rows: [
      { prd_id: "P-1", title: "Spec P-1", status: "approved", sync_state: "in_sync", file_name: "P-1 — Spec.md", error: "" },
    ],
    report: null,
    last_run: { at: null, export_status: null, error: "" },
    ...over,
  };
}

const syncStorage = vi.fn(async () => status(publication()));
const setPublishing = vi.fn(async (_on: boolean) => ({ ...destination(), push: null }));
const saveSyncStorage = vi.fn();
const runSyncStorage = vi.fn();
const saveDestination = vi.fn();

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => [
      { id: "core", name: "Core", accent: "#a78bfa", visibility: "private", description: "", share_global_memory: false, auto_extract: true, mcp_enabled: true, embed_model: "" },
    ]),
    me: vi.fn(async () => ({ name: "Alex Cain" })),
    specLibrary: vi.fn(async () => library()),
    syncStorage: (...a: unknown[]) => syncStorage(...(a as [])),
    setPublishing: (...a: unknown[]) => setPublishing(...(a as [boolean])),
    saveSyncStorage: (...a: unknown[]) => saveSyncStorage(...a),
    runSyncStorage: (...a: unknown[]) => runSyncStorage(...a),
    saveDestination: (...a: unknown[]) => saveDestination(...a),
  },
}));

function renderList() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/prds"]}>
        <ProjectProvider>
          <Routes>
            <Route path="/prds" element={<SpecsLibraryView />} />
          </Routes>
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const panel = () => screen.getByRole("region", { name: "Publication" });

async function shows(pub: PublicationFact | undefined, over: Partial<SyncStorageStatus> = {}) {
  syncStorage.mockImplementation(async () => status(pub, over));
  renderList();
  await screen.findByTestId("fact-last-result");
  return panel();
}

beforeEach(() => {
  syncStorage.mockReset();
  setPublishing.mockReset().mockImplementation(async () => ({ ...destination(), push: null }));
  saveSyncStorage.mockReset();
  runSyncStorage.mockReset();
  saveDestination.mockReset();
});

describe("Publication panel (GRPH-1765)", () => {
  it("with no destination it says unconfigured, names the empty field, and is not published", async () => {
    const d = destination({ state: "unconfigured", source: null, path: "", branch: "", missing: "path" });
    const p = await shows(publication({ destination: d, publishing: { on: false, changed_by: "box_admin", can_change: true, linked: false } }));
    const fact = within(p).getByTestId("fact-destination");
    expect(fact).toHaveTextContent("unconfigured");
    expect(fact).toHaveTextContent("the path is empty");
    const last = within(p).getByTestId("fact-last-result");
    expect(last).toHaveTextContent("not run");
    expect(last).not.toHaveTextContent(/^published/);
    expect(last).toHaveTextContent("No commit has been published from this box.");
  });

  it("names a blank branch", async () => {
    const d = destination({ state: "unconfigured", branch: "", missing: "branch" });
    const p = await shows(publication({ destination: d }));
    expect(within(p).getByTestId("fact-destination")).toHaveTextContent("the branch is empty");
  });

  it("an empty earned set says nothing_earned and not a published empty policy", async () => {
    const p = await shows(publication({ last: { result: "nothing_earned", reason: "", at: now } }));
    const last = within(p).getByTestId("fact-last-result");
    expect(last).toHaveTextContent("nothing earned");
    expect(last).toHaveTextContent("not a published empty policy");
    expect(within(last).queryByTestId("last-commit")).toBeNull();
  });

  it("after a successful push it shows the remote, the branch, and the commit", async () => {
    const p = await shows(publication({
      last: { result: "published", reason: "", at: now },
      last_published: { commit: "9f3e4f3c", remote: "github.com/acme/policy", branch: "policy", at: now },
    }));
    const commit = within(p).getByTestId("last-commit");
    expect(commit).toHaveTextContent("9f3e4f3c");
    expect(commit).toHaveTextContent("github.com/acme/policy");
    expect(commit).toHaveTextContent("policy");
  });

  it("no_credential, rejected, and unknown are three different facts without the path", async () => {
    const texts: string[] = [];
    for (const result of ["no_credential", "rejected", "unknown"] as const) {
      const pub = publication({ last: { result, reason: "the remote said no", at: now } });
      syncStorage.mockImplementation(async () => status(pub));
      const { unmount } = renderList();
      const last = await screen.findByTestId("fact-last-result");
      texts.push(last.textContent ?? "");
      expect(panel()).not.toHaveTextContent("/home/");
      unmount();
    }
    expect(new Set(texts).size).toBe(3);
    expect(texts[0]).toContain("no credential");
    expect(texts[1]).toContain("rejected");
    expect(texts[2]).toContain("unknown");
  });

  it("a failed rule pull says rules_unknown, names the reason, and keeps the previous commit", async () => {
    const p = await shows(publication({
      last: { result: "rules_unknown", reason: "the console answered 503", at: now },
      last_published: { commit: "1111aaaa", remote: "github.com/acme/policy", branch: "policy", at: now },
    }));
    const last = within(p).getByTestId("fact-last-result");
    expect(last).toHaveTextContent("rules unknown");
    expect(last).toHaveTextContent("the console answered 503");
    expect(within(last).getByTestId("last-commit")).toHaveTextContent("1111aaaa");
    expect(within(last).getByTestId("last-commit")).toHaveTextContent("rules/decisions.json");
  });

  it("a rejected push shows the reason and still the previous commit", async () => {
    const p = await shows(publication({
      last: { result: "rejected", reason: "authentication failed", at: now },
      last_published: { commit: "2222bbbb", remote: "github.com/acme/policy", branch: "policy", at: now },
    }));
    const last = within(p).getByTestId("fact-last-result");
    expect(last).toHaveTextContent("authentication failed");
    expect(within(last).getByTestId("last-commit")).toHaveTextContent("Last published commit 2222bbbb");
  });

  it("a folder conflict and a failed publish are both on screen, each with its own control", async () => {
    const p = await shows(
      publication({ last: { result: "remote_changed", reason: "rules/decisions.json differs", at: now } }),
      { report: conflictReport },
    );
    const sync = screen.getByRole("region", { name: "Sync storage" });
    expect(within(sync).getByTestId("sync-conflicts")).toHaveTextContent("P-1");
    expect(within(p).getByTestId("fact-last-result")).toHaveTextContent("remote changed");
    // The publication panel offers no take-file or take-ledger.
    expect(within(p).queryByRole("button", { name: /take/i })).toBeNull();
    expect(within(p).queryByRole("button", { name: /conflict/i })).toBeNull();
    // The publish control is the switch. It writes no body: no sync run, no folder save.
    await userEvent.click(within(p).getByRole("button", { name: "Turn publishing off" }));
    await waitFor(() => expect(setPublishing).toHaveBeenCalledWith(false));
    expect(runSyncStorage).not.toHaveBeenCalled();
    expect(saveSyncStorage).not.toHaveBeenCalled();
    expect(saveDestination).not.toHaveBeenCalled();
  });

  it("someone who is not the box admin sees publishing and cannot change it", async () => {
    const p = await shows(publication({
      publishing: { on: false, changed_by: "box_admin", can_change: false, linked: true },
      credential: { set: true, mode: "file" },
    }));
    const fact = within(p).getByTestId("fact-publishing");
    expect(fact).toHaveTextContent("Publishing is off.");
    expect(fact).toHaveTextContent("Only the box admin can change this.");
    expect(fact).toHaveTextContent("cannot turn publishing on for this box");
    expect(within(fact).queryByRole("button")).toBeNull();
    expect(within(p).getByTestId("fact-credential")).toHaveTextContent("set");
  });

  it("the credential path is shown when the box answers it, and not set says so", async () => {
    let p = await shows(publication({ credential: { set: true, mode: "file", path: "/etc/graphban/deploy-key" } }));
    expect(within(p).getByTestId("fact-credential")).toHaveTextContent("/etc/graphban/deploy-key");
    document.body.innerHTML = "";
    p = await shows(publication({ credential: { set: false, mode: null } }));
    expect(within(p).getByTestId("fact-credential")).toHaveTextContent("not set");
  });

  it("a previous destination is shown muted after an unlink or a URL change", async () => {
    const d = destination({
      source: "org", url: "github.com/acme/policy-2", path: "",
      previous: { path: "", url: "github.com/acme/policy", branch: "policy" },
    });
    const p = await shows(publication({ destination: d }));
    expect(within(p).getByTestId("fact-destination")).toHaveTextContent(
      "Previous destination, not used: github.com/acme/policy · policy",
    );
  });

  it("a payload without publication facts says not reported, not off", async () => {
    const p = await shows(undefined, { destination: destination({ publishing: true }) });
    expect(within(p).getByTestId("fact-last-result")).toHaveTextContent("not reported");
    expect(within(p).getByTestId("fact-credential")).toHaveTextContent("not reported");
    expect(within(p).getByTestId("fact-publishing")).toHaveTextContent("Publishing is on.");
  });
});

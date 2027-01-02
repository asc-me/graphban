import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ProjectProvider } from "@/features/ProjectContext";
import type { PrdCoverage, PrdCoverageSection } from "@/lib/types";

/** GRPH-2140, found on a closed PRD in the 2026-12-04 walk:
 *  1. "Linked · 0 items" while Coverage listed the PRD's done items — an item carrying the
 *     PRD's `prd_id` was not counted as linked.
 *  2. "2/8 sections covered" where the six uncovered sections were framing.
 *  3. A closed PRD's source and AI edit actions still looked editable. */

vi.mock("@/features/assistant/AssistantPanel", () => ({ AssistantPanel: () => <div>assistant panel</div> }));
vi.mock("@/features/prds/GrillPanel", () => ({ GrillPanel: () => <div>grill panel</div> }));
vi.mock("@/features/prds/ApprovalEval", () => ({ ApprovalEval: () => <div>approval eval</div> }));

const mocks = vi.hoisted(() => ({
  prd: vi.fn(),
  prdCoverage: vi.fn(),
  items: vi.fn(),
  prdRenumbers: vi.fn(),
  specLibrary: vi.fn(),
  updatePrd: vi.fn(),
  decomposePrd: vi.fn(),
  specPrd: vi.fn(),
  closeReport: vi.fn(),
  prdFinalCheck: vi.fn(),
  myMemberships: vi.fn(),
  answerSpecLive: vi.fn(),
  requestRebaseline: vi.fn(),
}));

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => [{ id: "core", name: "Core", tag: "GRPH" }]),
    platform: vi.fn(async () => ({ effective_chat_provider: "anthropic" })),
    prd: mocks.prd,
    prdVersions: vi.fn(async () => []),
    grillState: vi.fn(async () => null),
    intentDiff: vi.fn(async () => null),
    prdRequests: vi.fn(async () => []),
    prdCoverage: mocks.prdCoverage,
    items: mocks.items,
    prdRenumbers: mocks.prdRenumbers,
    specLibrary: mocks.specLibrary,
    updatePrd: mocks.updatePrd,
    decomposePrd: mocks.decomposePrd,
    specPrd: mocks.specPrd,
    closeReport: mocks.closeReport,
    prdFinalCheck: mocks.prdFinalCheck,
    myMemberships: mocks.myMemberships,
    answerSpecLive: mocks.answerSpecLive,
    requestRebaseline: mocks.requestRebaseline,
  },
}));

vi.mock("@/lib/publicApi", () => ({ publicApi: { uploadAttachment: vi.fn() } }));

const { PrdView } = await import("@/features/prds/PrdView");

function section(name: string, implementable: boolean, itemIds: string[] = []): PrdCoverageSection {
  return {
    section: name, implementable, item_count: itemIds.length, done: itemIds.length, resolved: 0,
    by_status: itemIds.length ? { done: itemIds.length } : {}, gap: implementable && itemIds.length === 0,
    empty: false, high_fidelity: 0, open_high_fidelity: 0, item_ids: itemIds,
  };
}

function coverage(): PrdCoverage {
  const sections = [
    section("Problem", false), section("Goals", false), section("Non-goals", false),
    section("S1", true, ["GRPH-1978"]), section("S2", true, ["GRPH-1979"]),
    section("Wire source of truth", false), section("Failure modes", false), section("Open questions", false),
  ];
  return {
    prd_id: "GRPH-P103", title: "Closed one", status: "closed", sections,
    section_count: 8, implementable_sections: 2, sections_with_tasks: 2, gaps: [],
    shaped: true, empty_sections: [], total_items: 2, done_items: 2, resolved_items: 0, percent_done: 100,
    open_high_fidelity: 0,
  };
}

// GRPH-2996: a client built per render and never torn down left a notify batch on a
// setTimeout that ran after jsdom was gone ("window is not defined"), turning a passing run red.
const clients: QueryClient[] = [];

async function show(status: string, at = "", extra: Record<string, unknown> = {}) {
  mocks.prd.mockResolvedValue({
    id: "GRPH-P103", title: "Closed one", status, version: "v1.0",
    linked: [], updated_at: "2026-12-01", project_id: "core",
    body: "## S1\n\nBuild it.", created_at: "2026-11-01", ...extra,
  });
  // Two items carrying the PRD's prd_id and one that does not; none linked explicitly.
  mocks.items.mockResolvedValue([
    { id: "GRPH-1978", title: "Build S1", status: "done", prd_id: "GRPH-P103" },
    { id: "GRPH-1979", title: "Build S2", status: "done", prd_id: "GRPH-P103" },
    { id: "GRPH-5", title: "Elsewhere", status: "next", prd_id: "GRPH-P9" },
  ]);
  mocks.prdCoverage.mockResolvedValue(coverage());
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  clients.push(qc);
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[`/prds/GRPH-P103${at.startsWith("#") ? at : "?view=edit" + at}`]}>
        <ProjectProvider>
          <Routes>
            <Route path="/prds/:id" element={<PrdView />} />
          </Routes>
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await screen.findByTestId("prd-view");
}

async function openTab(name: string) {
  await userEvent.setup().click(within(screen.getByTestId("prd-editor-tabs")).getByRole("button", { name }));
}

afterEach(async () => {
  cleanup();
  for (const qc of clients.splice(0)) {
    await qc.cancelQueries();
    qc.clear();
  }
  // Let any notify batch already scheduled run while the window still exists.
  await new Promise((resolve) => setTimeout(resolve, 0));
});

beforeEach(() => {
  Object.values(mocks).forEach((m) => m.mockReset());
  mocks.prdRenumbers.mockResolvedValue([]);
  mocks.specLibrary.mockResolvedValue({ prds: [], preamble: null, documents: [], conflict_ids: [], documents_other: [] });
  mocks.myMemberships.mockResolvedValue([{ project_id: "core", access: "write" }]);
  mocks.prdFinalCheck.mockResolvedValue({ checks: [] });
});

describe("PRD page linked items, coverage and closed state (GRPH-2140)", () => {
  it("counts and lists items carrying the PRD's prd_id as linked", async () => {
    await show("approved");
    expect(await screen.findByText(/Linked · 2 items/)).toBeInTheDocument();
    await openTab("Linked");
    const list = screen.getByTestId("prd-linked-items");
    expect(list).toHaveTextContent("Linked items · 2");
    expect(within(list).getByText("Build S1")).toBeInTheDocument();
    expect(within(list).getByText("Build S2")).toBeInTheDocument();
    expect(within(list).queryByText("Elsewhere")).toBeNull();
  });

  it("lists the PRD's reference documents with a link to the reader (GRPH-2999)", async () => {
    mocks.specLibrary.mockResolvedValue({
      prds: [], preamble: null, documents: [], conflict_ids: [],
      documents_other: [
        { kind: "reference", id: "doc-1", title: "Runbook", version: 2, content_hash: "h", prd_id: "GRPH-P103" },
        { kind: "reference", id: "doc-2", title: "Other PRD's notes", version: 1, content_hash: "h", prd_id: "GRPH-P9" },
      ],
    });
    await show("approved");
    await openTab("Linked");
    const list = screen.getByTestId("prd-reference-documents");
    expect(await within(list).findByText(/Reference documents · 1/)).toBeInTheDocument();
    expect(within(list).getByTestId("prd-reference-doc-1")).toHaveAttribute("href", "/prds/documents/doc-1");
    expect(within(list).queryByText("Other PRD's notes")).toBeNull();
  });

  it("counts demanding sections only and names the framing it left out", async () => {
    await show("approved");
    await openTab("Coverage");
    expect(await screen.findByText(/2\/2 sections covered/)).toBeInTheDocument();
    expect(screen.queryByText(/2\/8 sections covered/)).toBeNull();
    expect(screen.getByTestId("coverage-framing-note")).toHaveTextContent("6 framing sections left out");
  });

  it("opens a closed PRD in Read, with no Edit and no save", async () => {
    await show("closed");
    expect(screen.getByTestId("prd-read")).toBeInTheDocument();
    expect(screen.queryByTestId("prd-view-edit")).toBeNull();
    expect(screen.queryByTestId("prd-source")).toBeNull();
    expect(screen.queryByTestId("prd-save")).toBeNull();
  });

  it("lists each citation the rename changed on the PRD page", async () => {
    mocks.prdRenumbers.mockResolvedValue([
      {
        id: 4,
        project_id: "core",
        prd_id: "GRPH-P103",
        old_id: "PRD-1",
        new_id: "PRD-4",
        console_spec: "absent",
        citations: [{ where: "prds.body", id: "PRD-4", owner: "prd" }],
        message:
          "Renamed PRD-1 to PRD-4. The console holds no spec under PRD-1; local citations of PRD-1 point at nothing.",
      },
    ]);
    await show("draft");
    const list = await screen.findByTestId("prd-renumber-citations");
    expect(list).toHaveTextContent("prds.body (PRD-4)");
    expect(screen.getByTestId("prd-renumber-notice")).toHaveTextContent("Renamed PRD-1 to PRD-4");
  });

  it("opens at the heading the address names (GRPH-3000)", async () => {
    const scrolled: string[] = [];
    Element.prototype.scrollIntoView = function scrollIntoView(this: Element) {
      scrolled.push(this.id);
    };
    await show("draft", "#s1");
    expect(await screen.findByRole("heading", { name: "S1" })).toHaveAttribute("id", "s1");
    await waitFor(() => expect(scrolled).toEqual(["s1"]));
  });

  it("leaves an open PRD editable", async () => {
    await show("draft");
    expect(screen.getByTestId("prd-source")).not.toHaveAttribute("readonly");
    expect(screen.getByTestId("prd-assist")).toBeEnabled();
    expect(screen.getByTestId("prd-grill")).toBeEnabled();
  });

  it("shows the final check counts and each named rule (GRPH-3475)", async () => {
    mocks.prdFinalCheck.mockResolvedValue({
      checks: [{
        id: "SFC-1", prd_id: "GRPH-P103", slug: "auth-flow", spec_version: "1.0", commit: "abc",
        counts: { matches: 1, matches_by_reading: 0, differs: 1, not_verified: 1 },
        named: { matches: ["sessions expire"], differs: ["only an admin can delete"],
                 not_verified: ["keys rotate"] },
        verdicts: [],
      }],
    });
    await show("approved");
    const panel = await screen.findByTestId("prd-final-check");
    expect(panel).toHaveTextContent("1 match, 1 differ, 1 not verified");
    expect(screen.getByTestId("prd-final-matches")).toHaveTextContent("sessions expire");
    expect(screen.getByTestId("prd-final-differs")).toHaveTextContent("only an admin can delete");
    expect(screen.getByTestId("prd-final-not-verified")).toHaveTextContent("keys rotate");
  });

  it("names a reviewed spec that has no final check yet (GRPH-3475)", async () => {
    mocks.prdFinalCheck.mockResolvedValue({ checks: [], missing: ["auth-flow"] });
    await show("approved");
    expect(await screen.findByTestId("prd-final-check-missing")).toHaveTextContent(
      "No final check for auth-flow");
  });

  it("says when the only final check read another version of the spec (GRPH-3475)", async () => {
    mocks.prdFinalCheck.mockResolvedValue({
      checks: [], missing: ["auth-flow"],
      stale: [{ slug: "auth-flow", version: "2.0", checked_version: "1.0" }],
    });
    await show("approved");
    expect(await screen.findByTestId("prd-final-check-missing")).toHaveTextContent(
      "The final check of auth-flow read version 1.0, and this PRD approved 2.0");
  });
});

describe("what cites this PRD (GRPH-3008)", () => {
  it("lists each citation from cited_by, linking a citing PRD", async () => {
    await show("draft", "", {
      cited_by_state: "built",
      cited_by: [
        { source_kind: "prd", source_id: "GRPH-P9", title: "Upstream", token: "@prd:GRPH-P103#S1" },
        { source_kind: "item", source_id: "GRPH-77", title: "A task", token: "@prd:GRPH-P103" },
      ],
    });
    await openTab("Linked");
    const list = screen.getByTestId("cited-by");
    expect(list).toHaveTextContent("Cited by · 2");
    const rows = within(list).getAllByTestId("cited-by-row");
    expect(rows[0]).toHaveAttribute("href", "/prds/GRPH-P9");
    expect(rows[0]).toHaveTextContent("@prd:GRPH-P103#S1");
    expect(rows[1]).toHaveTextContent("A task");
  });

  it("says nothing cites it on an empty list, and not built on a null one", async () => {
    await show("draft", "", { cited_by_state: "built", cited_by: [] });
    await openTab("Linked");
    expect(screen.getByTestId("cited-by-empty")).toHaveTextContent("Nothing cites this.");
    cleanup();
    await show("draft", "", { cited_by_state: "not_built", cited_by: null });
    await openTab("Linked");
    expect(screen.getByTestId("cited-by-not-built")).toBeInTheDocument();
    expect(screen.queryByTestId("cited-by-empty")).toBeNull();
  });

  it("names the citations a save broke, and the save is not refused", async () => {
    mocks.updatePrd.mockResolvedValue({
      id: "GRPH-P103", status: "draft",
      broken_citations: [{ source_kind: "prd", source_id: "GRPH-P9", token: "@prd:GRPH-P103#S1" }],
    });
    await show("draft");
    const user = userEvent.setup();
    await user.type(screen.getByTestId("prd-source"), "x");
    await user.click(screen.getByTestId("prd-save"));
    const notice = await screen.findByTestId("broken-citations");
    expect(mocks.updatePrd).toHaveBeenCalled();
    expect(notice).toHaveTextContent("Saved.");
    expect(within(notice).getByTestId("broken-citation")).toHaveTextContent("GRPH-P9 cites @prd:GRPH-P103#S1");
  });
});

describe("Fill gaps failure (GRPH-3372)", () => {
  it("shows the server's reason when the fill is refused", async () => {
    await show("approved");
    mocks.prdCoverage.mockResolvedValue({ ...coverage(), status: "approved", gaps: ["S3"] });
    mocks.decomposePrd.mockRejectedValue(new Error("section S3 has no acceptance"));
    await openTab("Coverage");
    await userEvent.setup().click(await screen.findByRole("button", { name: /Fill 1 gap/ }));
    expect(await screen.findByTestId("fill-gaps-error")).toHaveTextContent("section S3 has no acceptance");
  });
});

describe("PRD page asks whether a closed PRD's spec versions are live (GRPH-3388)", () => {
  const spec = (over: Record<string, unknown> = {}) => ({
    project: "core", slug: "auth-flow", relation: "changes", base: null, version: "1.0",
    live_version: "1.0", behind: 0, live: false, version_state: "approved", ...over,
  });
  function setup(opts: { deferred?: boolean; specs?: unknown[] } = {}) {
    const deferred = opts.deferred ?? true;
    mocks.specPrd.mockResolvedValue({
      prd_id: "GRPH-P103", status: "closed", version: "v1.0", content_hash: "h", baseline_hash: "b",
      baseline_version: "v1.0", design_set: null, specs: opts.specs ?? [spec()],
    });
    mocks.closeReport.mockResolvedValue({
      governed: true, original_version: "v1.0", sections: [], dropped: [], expanded_scope: [],
      added_after_approval: [],
      closed: { closed_at: "x", closed_by: "user:1", mode: "m", baseline_version: "v1.0", verdict: "", disclosure: null,
        dispositions: deferred ? [{ section: "S2", disposition: "deferred", target: null, reason: "later" }] : [] },
    });
  }

  it("answering live posts the answer and refreshes the state", async () => {
    setup();
    mocks.answerSpecLive.mockResolvedValue([]);
    await show("closed");
    const row = await screen.findByTestId("spec-live-row");
    expect(row).toHaveTextContent("auth-flow@1.0");
    // After the answer the server reports the version live.
    mocks.specPrd.mockResolvedValue({
      prd_id: "GRPH-P103", status: "closed", version: "v1.0", content_hash: "h", baseline_hash: "b",
      baseline_version: "v1.0", design_set: null, specs: [spec({ live: true, version_state: "live" })],
    });
    await userEvent.setup().click(within(row).getByRole("button", { name: "Mark live" }));
    expect(mocks.answerSpecLive).toHaveBeenCalledWith("GRPH-P103", { "auth-flow@1.0": true });
    await waitFor(() => expect(screen.queryByTestId("spec-live")).toBeNull());
  });

  it("does not ask for an open PRD", async () => {
    setup();
    await show("approved");
    await waitFor(() => expect(mocks.specPrd).toHaveBeenCalled());
    expect(screen.queryByTestId("spec-live")).toBeNull();
  });

  it("does not ask when nothing was deferred", async () => {
    setup({ deferred: false });
    await show("closed");
    await waitFor(() => expect(mocks.closeReport).toHaveBeenCalled());
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.queryByTestId("spec-live")).toBeNull();
  });

  it("does not ask about a version already live or superseded", async () => {
    setup({ specs: [spec({ live: true, version_state: "live" }), spec({ slug: "old", version: "1.0", live_version: "2.0", version_state: "superseded" })] });
    await show("closed");
    await waitFor(() => expect(mocks.closeReport).toHaveBeenCalled());
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.queryByTestId("spec-live")).toBeNull();
  });

  it("asks about 2.0 while 1.0 is still live, and posts that version", async () => {
    setup({ specs: [spec({
      base: "1.0", version: "2.0", live_version: "1.0", behind: 0, live: true, version_state: "approved",
    })] });
    mocks.answerSpecLive.mockResolvedValue([]);
    await show("closed");
    const row = await screen.findByTestId("spec-live-row");
    expect(row).toHaveTextContent("auth-flow@2.0");
    await userEvent.setup().click(within(row).getByRole("button", { name: "Mark live" }));
    expect(mocks.answerSpecLive).toHaveBeenCalledWith("GRPH-P103", { "auth-flow@2.0": true });
  });

  it("shows a refusal in words beside the question", async () => {
    setup();
    mocks.answerSpecLive.mockRejectedValue(new Error(JSON.stringify({ detail: "auth-flow@1.0 is not a version GRPH-P103 produced" })));
    await show("closed");
    const row = await screen.findByTestId("spec-live-row");
    await userEvent.setup().click(within(row).getByRole("button", { name: "Mark live" }));
    expect(await within(row).findByRole("alert")).toHaveTextContent("is not a version GRPH-P103 produced");
  });

  it("shows the state and no controls without write access", async () => {
    setup();
    mocks.myMemberships.mockResolvedValue([{ project_id: "core", access: "read" }]);
    await show("closed");
    const row = await screen.findByTestId("spec-live-row");
    expect(row).toHaveTextContent("approved, not live");
    expect(within(row).queryByRole("button")).toBeNull();
  });
});

/** GRPH-3651: the diagram line and the phone's pane switch. CSS visibility is measured in
 *  e2e/prd-phone-layout.play.ts; jsdom sees which pane carries the phone-hidden class. */
describe("PrdEditorView approved PRD and phone panes", () => {
  const PLAIN = "## S1\n\nBuild it.";
  const DIAGRAM = "## S1\n\n```mermaid\nflowchart TD\n  a --> b\n```\n";

  it("says nothing about a diagram when an approved PRD has none", async () => {
    await show("approved", "", { body: PLAIN });
    await waitFor(() => expect(screen.getByTestId("prd-source")).toHaveValue(PLAIN));
    expect(screen.queryByText(/This diagram is part of/)).toBeNull();
    // GRPH-3683: the form is no longer a bar above the text; a button in the Reference block opens it.
    expect(screen.queryByLabelText("Rebaseline reason")).toBeNull();
    await userEvent.setup().click(await screen.findByTestId("request-rebaseline-open"));
    expect(screen.getByTestId("request-rebaseline-dialog")).toHaveTextContent("Request a rebaseline to change this approved PRD.");
  });

  it("names the diagram when an approved PRD has one, indented like the source", async () => {
    await show("approved", "", { body: DIAGRAM });
    // The preview names it under the drawing too; this is the line above the source.
    const source = await screen.findByTestId("prd-source-pane");
    const line = await within(source).findByTestId("diagram-baseline-refusal");
    expect(line).toHaveTextContent("This diagram is part of");
    expect(line).toHaveClass("px-5");
    await userEvent.setup().click(await screen.findByTestId("request-rebaseline-open"));
    expect(screen.getByTestId("request-rebaseline-dialog")).toHaveTextContent("change a diagram in this approved PRD.");
  });

  it("requests a rebaseline for an approved PRD with no diagram", async () => {
    mocks.requestRebaseline.mockResolvedValue({});
    await show("approved", "", { body: PLAIN });
    const user = userEvent.setup();
    await user.click(await screen.findByTestId("request-rebaseline-open"));
    await user.type(screen.getByLabelText("Rebaseline reason"), "wrong number");
    await user.click(screen.getByRole("button", { name: "Request rebaseline" }));
    expect(mocks.requestRebaseline).toHaveBeenCalledWith("GRPH-P103", { reason_type: "correction", reason: "wrong number" });
  });

  it("starts on Preview and keeps unsaved text across the Source switch", async () => {
    await show("draft", "", { body: PLAIN });
    await waitFor(() => expect(screen.getByTestId("prd-source")).toHaveValue(PLAIN));
    const user = userEvent.setup();
    const pane = within(screen.getByTestId("prd-pane-switch"));
    const source = screen.getByTestId("prd-source-pane");
    const view = screen.getByTestId("prd-view-pane");
    expect(source).toHaveClass("max-md:hidden");
    expect(view).not.toHaveClass("max-md:hidden");
    expect(pane.getByRole("button", { name: "Preview" })).toHaveAttribute("aria-pressed", "true");

    await user.click(pane.getByRole("button", { name: "Source" }));
    expect(source).not.toHaveClass("max-md:hidden");
    expect(view).toHaveClass("max-md:hidden");
    await user.type(screen.getByTestId("prd-source"), " More.");

    await user.click(pane.getByRole("button", { name: "Preview" }));
    expect(source).toHaveClass("max-md:hidden");
    await user.click(pane.getByRole("button", { name: "Source" }));
    expect(screen.getByTestId("prd-source")).toHaveValue(`${PLAIN} More.`);

    // A tab tapped from Source shows what it names.
    await openTab("Coverage");
    expect(view).not.toHaveClass("max-md:hidden");
    expect(source).toHaveClass("max-md:hidden");
  });
});

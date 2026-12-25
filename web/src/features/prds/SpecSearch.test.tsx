import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ProjectProvider } from "@/features/ProjectContext";
import type { SpecLibrary, SpecReferenceDocument, SpecSearch as SpecSearchReply, SpecSearchHit } from "@/lib/api";

/** GRPH-3000: the Specs page search box reads `GET /specs/search`, shows each hit with its
 *  heading and kind, and a hit opens the reader at that heading. */

const mocks = vi.hoisted(() => ({
  specLibrary: vi.fn(),
  syncStorage: vi.fn(),
  specSearch: vi.fn(),
  specDocument: vi.fn(),
}));

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => [{ id: "core", name: "Core", tag: "GRPH" }]),
    ...mocks,
  },
}));

const { SpecsLibraryView } = await import("@/features/prds/SpecsLibraryView");
const { ReferenceReaderView } = await import("@/features/prds/SpecReaderView");
const { hitHref, hitKindLabel, snippet } = await import("@/features/prds/SpecSearch");

const H = (c: string) => `sha256:${c.repeat(8)}`;

const LIBRARY: SpecLibrary = {
  prds: [{
    id: "GRPH-P7", title: "Grid", version: "v0.1", status: "draft", content_hash: H("a"),
    baseline_hash: null, baseline_version: null, sync_state: "in_sync", conflict: null,
  }],
  preamble: null,
  documents: [],
  conflict_ids: [],
};

const DRAFT_HIT: SpecSearchHit = {
  kind: "prd", status: "draft", heading: "Okapi notes", text: "The okapi grid is a draft.",
  match: "text", score: 1, source_id: "prd_7", prd_id: "prd_7", prd_key: "GRPH-P7", title: "Grid",
};
const REFERENCE_HIT: SpecSearchHit = {
  kind: "reference", status: "reference", heading: "Audit findings", text: "The okapi audit found two gaps.",
  match: "text", score: 1, source_id: "DOC-1", document_id: "DOC-1", title: "Audit",
};

const DOC: SpecReferenceDocument = {
  id: "DOC-1", kind: "reference", title: "Audit", version: 1, content_hash: H("b"), created_by: "key:alex",
  body_state: "stored",
  body: "## Scope\nWhat was read.\n\n## Audit findings\nThe okapi audit found two gaps.\n",
  sections: [
    { heading: "Scope", text: "What was read." },
    { heading: "Audit findings", text: "The okapi audit found two gaps." },
  ],
  history: [{ id: "DOC-1", version: 1, content_hash: H("b"), created_by: "key:alex", current: true }],
};

function Where() {
  const loc = useLocation();
  return <div data-testid="where">{loc.pathname + loc.hash}</div>;
}

function show() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } } });
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/prds"]}>
        <ProjectProvider>
          <Where />
          <Routes>
            <Route path="/prds/documents/:docId" element={<ReferenceReaderView />} />
            <Route path="/prds/:id" element={<div>prd reader</div>} />
            <Route path="/prds" element={<SpecsLibraryView />} />
          </Routes>
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const scrolled: string[] = [];

beforeEach(() => {
  scrolled.length = 0;
  Element.prototype.scrollIntoView = function scrollIntoView(this: Element) {
    scrolled.push(this.id);
  };
  mocks.specLibrary.mockReset();
  mocks.specLibrary.mockResolvedValue(LIBRARY);
  mocks.syncStorage.mockReset();
  mocks.syncStorage.mockResolvedValue(undefined);
  mocks.specDocument.mockReset();
  mocks.specDocument.mockResolvedValue(DOC);
  mocks.specSearch.mockReset();
  mocks.specSearch.mockImplementation(async (_pid: string, _q: string, kinds: string[]): Promise<SpecSearchReply> => ({
    results: kinds.includes("reference") ? [DRAFT_HIT, REFERENCE_HIT] : [DRAFT_HIT],
    kinds,
    text_matches_cut: 0,
  }));
});

describe("Specs page search box (GRPH-3000)", () => {
  it("shows hits with heading and kind as the person types, and a hit opens the reader at that heading", async () => {
    const user = userEvent.setup();
    show();
    await screen.findByTestId("spec-row-prd-GRPH-P7");
    expect(screen.queryByTestId("spec-search-results")).not.toBeInTheDocument();

    await user.type(screen.getByRole("searchbox", { name: "Search spec text" }), "okapi");

    // By default the box searches PRD baselines and draft PRDs, and nothing else.
    const first = await screen.findByTestId("spec-hit");
    expect(mocks.specSearch).toHaveBeenLastCalledWith("core", "okapi", ["prd", "draft"]);
    expect(within(first).getByTestId("spec-hit-kind")).toHaveTextContent("PRD draft");
    expect(within(first).getByTestId("spec-hit-heading")).toHaveTextContent("Okapi notes");
    expect(within(first).getByTestId("spec-hit-text")).toHaveTextContent("The okapi grid is a draft.");
    expect(first).toHaveAttribute("href", "/prds/GRPH-P7#okapi-notes");

    // A reference document is searched only once it is named, and its hit says what it is.
    await user.click(screen.getByRole("checkbox", { name: "Reference documents" }));
    await waitFor(() => expect(screen.getAllByTestId("spec-hit")).toHaveLength(2));
    expect(mocks.specSearch).toHaveBeenLastCalledWith("core", "okapi", ["prd", "draft", "reference"]);
    const reference = screen.getAllByTestId("spec-hit")[1];
    expect(within(reference).getByTestId("spec-hit-kind")).toHaveTextContent("Reference document");
    expect(within(reference).getByTestId("spec-hit-heading")).toHaveTextContent("Audit findings");

    // The hit opens the reader at the heading it matched.
    await user.click(reference);
    expect(screen.getByTestId("where")).toHaveTextContent("/prds/documents/DOC-1#audit-findings");
    const heading = await screen.findByRole("heading", { name: "Audit findings" });
    expect(heading).toHaveAttribute("id", "audit-findings");
    await waitFor(() => expect(scrolled).toEqual(["audit-findings"]));
  });

  it("says when nothing matches, in the server's words, and when no kind is ticked", async () => {
    mocks.specSearch.mockResolvedValue({
      results: [], kinds: ["prd", "draft"], text_matches_cut: 0, note: "no match; reference documents were excluded",
    });
    const user = userEvent.setup();
    show();
    await screen.findByTestId("spec-row-prd-GRPH-P7");
    await user.type(screen.getByRole("searchbox", { name: "Search spec text" }), "zebra");
    expect(await screen.findByTestId("spec-search-empty")).toHaveTextContent(
      "No spec text matches (no match; reference documents were excluded).",
    );

    const calls = mocks.specSearch.mock.calls.length;
    await user.click(screen.getByRole("checkbox", { name: "PRDs" }));
    expect(await screen.findByTestId("spec-search-no-kind")).toBeInTheDocument();
    expect(mocks.specSearch.mock.calls.length).toBe(calls);
  });

  it("routes each kind to its own reader and names it", () => {
    const contract: SpecSearchHit = {
      kind: "contract", status: "contract", heading: "Turnaround", text: "We answer within a day.",
      match: "text", score: 1, source_id: "DOC-9", document_id: "DOC-9", link_id: "PL-3",
    };
    expect(hitHref(contract)).toBe("/prds/contracts/PL-3#turnaround");
    expect(hitKindLabel(contract)).toBe("Contract");
    const preamble: SpecSearchHit = { ...contract, kind: "preamble", status: "preamble", heading: "", link_id: undefined };
    expect(hitHref(preamble)).toBe("/prds/preamble");
    expect(hitKindLabel(preamble)).toBe("Preamble");
    expect(hitKindLabel({ ...DRAFT_HIT, status: "baseline" })).toBe("PRD baseline");
    // A design row has no reader route here: it is drawn, not linked.
    expect(hitHref({ ...contract, kind: "design_prompt" })).toBeNull();
    const long = `${"filler ".repeat(60)}the okapi appears here ${"tail ".repeat(60)}`;
    expect(snippet(long, "okapi")).toMatch(/^….*okapi.*…$/);
  });
});

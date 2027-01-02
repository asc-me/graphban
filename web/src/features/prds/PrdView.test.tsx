import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ProjectProvider } from "@/features/ProjectContext";

/** GRPH-P173: the PRD page opens in Read or Edit, and a switch in the header changes it. */

vi.mock("@/features/assistant/AssistantPanel", () => ({ AssistantPanel: () => <div>assistant panel</div> }));
vi.mock("@/features/prds/GrillPanel", () => ({ GrillPanel: () => <div>grill panel</div> }));
vi.mock("@/features/prds/ApprovalEval", () => ({ ApprovalEval: () => <div>approval eval</div> }));

const mocks = vi.hoisted(() => ({ prd: vi.fn(), myMemberships: vi.fn(), specPrd: vi.fn(), prdVersions: vi.fn(), intentDiff: vi.fn() }));

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => [{ id: "core", name: "Core", tag: "GRPH" }]),
    platform: vi.fn(async () => ({ effective_chat_provider: "anthropic" })),
    prd: mocks.prd,
    prdVersions: mocks.prdVersions,
    grillState: vi.fn(async () => null),
    intentDiff: mocks.intentDiff,
    prdRequests: vi.fn(async () => []),
    prdRenumbers: vi.fn(async () => []),
    items: vi.fn(async () => []),
    specPrd: mocks.specPrd,
    specLibrary: vi.fn(async () => ({ specs: [], ideas: [] })),
    prdFinalCheck: vi.fn(async () => ({ checks: [] })),
    myMemberships: mocks.myMemberships,
  },
}));
vi.mock("@/lib/publicApi", () => ({ publicApi: { uploadAttachment: vi.fn() } }));

// useRefreshPrd today only calls useQueryClient (useContext, no hook slot). A later
// useCallback/useMemo inside it would make a conditional call throw on load, so the
// mock gives the hook a real slot and the loading-then-loaded tests catch that.
vi.mock("@/features/prds/PrdEditorView", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/features/prds/PrdEditorView")>();
  const React = await import("react");
  return {
    ...actual,
    useRefreshPrd: (id: string, projectId: string) => {
      React.useMemo(() => projectId, [projectId]);
      return actual.useRefreshPrd(id, projectId);
    },
  };
});

const { PrdView } = await import("@/features/prds/PrdView");

const clients: QueryClient[] = [];

function Where() {
  const l = useLocation();
  return <div data-testid="where">{l.pathname + l.search + l.hash}</div>;
}

async function show(status: string, access: "write" | "read", at = "", facts: unknown = null) {
  mocks.specPrd.mockResolvedValue(facts);
  mocks.prd.mockResolvedValue({
    id: "GRPH-P1", title: "A PRD", status, version: "v1.0", linked: [], updated_at: "", created_at: "",
    project_id: "core", body: "## S1\n\nBuild it.",
  });
  mocks.myMemberships.mockResolvedValue([{ project_id: "core", access }]);
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  clients.push(qc);
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[`/prds/GRPH-P1${at}`]}>
        <ProjectProvider>
          <Routes>
            <Route path="/prds/:id" element={<><PrdView /><Where /></>} />
          </Routes>
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await screen.findByTestId("prd-view");
}

const viewOf = () => screen.getByTestId("prd-view").getAttribute("data-view");

afterEach(async () => {
  cleanup();
  for (const qc of clients.splice(0)) {
    await qc.cancelQueries();
    qc.clear();
  }
  await new Promise((resolve) => setTimeout(resolve, 0));
});

beforeEach(() => {
  Object.values(mocks).forEach((m) => m.mockReset());
  mocks.prdVersions.mockResolvedValue([]);
  mocks.intentDiff.mockResolvedValue(null);
});

describe("which view opens", () => {
  it.each(["approved", "closed", "review"])("opens a %s PRD in Read", async (status) => {
    await show(status, "write");
    expect(viewOf()).toBe("read");
    expect(screen.getByTestId("prd-read")).toBeInTheDocument();
  });

  it("opens a draft in Edit for a writer and in Read for a reader", async () => {
    await show("draft", "write");
    expect(viewOf()).toBe("edit");
    expect(screen.getByTestId("prd-source")).toBeInTheDocument();
    cleanup();
    await show("draft", "read");
    expect(viewOf()).toBe("read");
  });

  it("does not show one view and then the other while the access is unknown", async () => {
    mocks.myMemberships.mockReturnValue(new Promise(() => {}));
    mocks.prd.mockResolvedValue({
      id: "GRPH-P1", title: "A PRD", status: "draft", version: "v1.0", linked: [], project_id: "core", body: "x",
    });
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    clients.push(qc);
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/prds/GRPH-P1"]}>
          <ProjectProvider>
            <Routes><Route path="/prds/:id" element={<PrdView />} /></Routes>
          </ProjectProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(await screen.findByText("Loading…")).toBeInTheDocument();
    expect(screen.queryByTestId("prd-view")).toBeNull();
  });
});

describe("the address chooses", () => {
  it("?view=edit and ?view=read open that view", async () => {
    await show("approved", "write", "?view=edit");
    expect(viewOf()).toBe("edit");
    cleanup();
    await show("draft", "write", "?view=read");
    expect(viewOf()).toBe("read");
  });

  it("?tab=requests opens Edit on that tab", async () => {
    await show("approved", "write", "?tab=requests");
    expect(viewOf()).toBe("edit");
    expect(screen.getByText("Linked", { selector: '[data-tab="requests"]' })).toBeInTheDocument();
    expect(screen.getByTestId("prd-view-pane")).toBeInTheDocument();
  });

  it("a heading in the address opens Read", async () => {
    await show("draft", "write", "#s1");
    expect(viewOf()).toBe("read");
    expect(await screen.findByRole("heading", { name: "S1" })).toHaveAttribute("id", "s1");
  });

  it("switching replaces the address", async () => {
    await show("approved", "write");
    await userEvent.setup().click(screen.getByTestId("prd-view-edit"));
    expect(viewOf()).toBe("edit");
    expect(screen.getByTestId("where")).toHaveTextContent("?view=edit");
    await userEvent.setup().click(screen.getByTestId("prd-view-read"));
    expect(screen.getByTestId("where")).toHaveTextContent("?view=read");
  });
});

describe("who can edit", () => {
  it("shows no Edit on a closed PRD, and ?view=edit opens Read", async () => {
    await show("closed", "write", "?view=edit");
    expect(viewOf()).toBe("read");
    expect(screen.queryByTestId("prd-view-edit")).toBeNull();
  });

  it("shows no Edit to a reader, and ?view=edit opens Read", async () => {
    await show("draft", "read", "?view=edit");
    expect(viewOf()).toBe("read");
    expect(screen.queryByTestId("prd-view-edit")).toBeNull();
  });

  it("shows Save in Read once there is unsaved text, and both views share it", async () => {
    await show("draft", "write");
    const user = userEvent.setup();
    await user.type(screen.getByTestId("prd-source"), " More.");
    await user.click(screen.getByTestId("prd-view-read"));
    expect(screen.getByTestId("prd-save")).toHaveTextContent("Save");
    expect(screen.getByTestId("prd-read")).toHaveTextContent("More.");
  });

});

/** GRPH-3682: Read starts with the text, so the facts sit under it. A closed PRD and a person
 *  who cannot write have no Edit: Read is the only place they can see them. */
describe("the facts in Read", () => {
  const H = (c: string) => `sha256:${c.repeat(64)}`;
  const facts = (status: string, baselined = true) => ({
    prd_id: "GRPH-P1", status, version: "v1.0", content_hash: H("a"),
    baseline_hash: baselined ? H("b") : null, baseline_version: baselined ? "v1.0" : null, design_set: null,
    specs: [{ slug: "billing", version: "1.0", relation: "relies", project: "core", version_state: "approved" }],
  });
  const follows = (a: Element, b: Element) =>
    (a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0;

  it.each([
    ["a closed PRD", "closed", "write", ""],
    ["a person who cannot write", "approved", "read", ""],
    ["a person who cannot write and asks for Edit", "review", "read", "?view=edit"],
  ] as const)("%s reads its baseline and its specs beside the text", async (_who, status, access, at) => {
    await show(status, access, at, facts(status));
    expect(viewOf()).toBe("read");
    const read = screen.getByTestId("prd-read");
    const baseline = await within(read).findByTestId("hash-baseline");
    expect(within(read).getByTestId("prd-spec-row")).toHaveTextContent("billing 1.0");
    expect(within(read).getByTestId("prd-specs-relies")).toHaveTextContent("Specs this PRD relies on · 1");
    if (status === "closed") expect(within(read).getByTestId("closed-line")).toBeInTheDocument();
    if (status === "review") expect(within(read).getByTestId("hash-live")).toBeInTheDocument();
    if (status === "approved") expect(within(read).getByTestId("approved-line")).toBeInTheDocument();
    // In the side column, once: nothing is above the text and nothing is under it.
    const column = within(read).getByTestId("prd-read-facts");
    expect(within(column).getByTestId("hash-baseline")).toBe(baseline);
    expect(screen.getAllByTestId("hash-baseline")).toHaveLength(1);
    expect(screen.getAllByTestId("spec-facts")).toHaveLength(1);
    expect(column.contains(screen.getByTestId("spec-facts"))).toBe(true);
    expect(screen.getAllByTestId("prd-specs")).toHaveLength(1);
  });

  it("says a PRD has no baseline, to a person who cannot write", async () => {
    await show("review", "read", "", facts("review", false));
    const read = screen.getByTestId("prd-read");
    expect(await within(read).findByTestId("no-baseline")).toHaveTextContent("no baseline");
    expect(within(read).getByTestId("prd-reference")).toContainElement(within(read).getByTestId("no-baseline"));
    expect(within(read).queryByTestId("hash-baseline")).toBeNull();
  });

  it("keeps the facts on the approved version's text, which is not the Read layout", async () => {
    mocks.intentDiff.mockResolvedValue({ governed: true, baseline_version: "1.0", pending: null, sections: [] });
    mocks.prdVersions.mockResolvedValue([{ id: 1, version: "1.0", date: "", note: "", body: "## Approved text", created_at: "" }]);
    await show("draft", "write", "?view=read", facts("draft"));
    await userEvent.setup().click(await screen.findByTestId("prd-open-approved"));
    const pane = screen.getByTestId("prd-approved-text");
    expect(screen.queryByTestId("prd-read")).toBeNull();
    expect(follows(await screen.findByTestId("hash-baseline"), pane)).toBe(true);
    expect(screen.getAllByTestId("spec-facts")).toHaveLength(1);
    expect(screen.getAllByTestId("prd-specs")).toHaveLength(1);
  });

  it("shows an approved PRD's baseline once in Edit, beside the way to ask for a rebaseline", async () => {
    await show("approved", "write", "?view=edit", facts("approved"));
    // The facts band has the baseline; the rebaseline band under it does not say it again.
    const baseline = await screen.findByTestId("hash-baseline");
    expect(screen.getAllByTestId("hash-baseline")).toHaveLength(1);
    expect(screen.getByTestId("spec-facts")).toContainElement(baseline);
    expect(screen.queryByTestId("prd-reference")).toBeNull();
    expect(await screen.findByTestId("request-rebaseline-open")).toBeInTheDocument();
    expect(follows(screen.getByTestId("request-rebaseline"), screen.getByTestId("prd-source"))).toBe(true);
  });

  it("keeps the facts above the text in Edit", async () => {
    await show("draft", "write", "?view=edit", facts("draft"));
    const baseline = await screen.findByTestId("hash-baseline");
    expect(screen.getByTestId("draft-line")).toBeInTheDocument();
    expect(follows(baseline, screen.getByTestId("prd-source"))).toBe(true);
    expect(screen.getAllByTestId("spec-facts")).toHaveLength(1);
    expect(screen.queryByTestId("prd-read-facts")).toBeNull();
  });
});

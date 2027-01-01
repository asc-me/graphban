import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ProjectProvider } from "@/features/ProjectContext";

/** GRPH-P173: the PRD page opens in Read or Edit, and a switch in the header changes it. */

vi.mock("@/features/assistant/AssistantPanel", () => ({ AssistantPanel: () => <div>assistant panel</div> }));
vi.mock("@/features/prds/GrillPanel", () => ({ GrillPanel: () => <div>grill panel</div> }));
vi.mock("@/features/prds/ApprovalEval", () => ({ ApprovalEval: () => <div>approval eval</div> }));

const mocks = vi.hoisted(() => ({ prd: vi.fn(), myMemberships: vi.fn() }));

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
    prdRenumbers: vi.fn(async () => []),
    items: vi.fn(async () => []),
    specPrd: vi.fn(async () => null),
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

async function show(status: string, access: "write" | "read", at = "") {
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

  it("leaves the facts and specs bands out of Read, and keeps them in Edit", async () => {
    await show("draft", "write", "?view=read");
    expect(screen.queryByTestId("spec-facts")).toBeNull();
    expect(screen.queryByTestId("prd-specs")).toBeNull();
    cleanup();
    await show("draft", "write", "?view=edit");
    expect(await screen.findByTestId("spec-facts")).toBeInTheDocument();
    expect(screen.getByTestId("prd-specs")).toBeInTheDocument();
  });
});

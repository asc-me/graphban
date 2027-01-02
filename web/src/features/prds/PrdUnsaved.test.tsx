import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { BrowserRouter, Link, MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ProjectProvider } from "@/features/ProjectContext";

/** GRPH-3681: unsaved text survives the Read / Edit switch, leaving asks first, and a newer draft is named. */

vi.mock("@/features/assistant/AssistantPanel", () => ({ AssistantPanel: () => <div>assistant panel</div> }));
vi.mock("@/features/prds/GrillPanel", () => ({ GrillPanel: () => <div>grill panel</div> }));
vi.mock("@/features/prds/ApprovalEval", () => ({ ApprovalEval: () => <div>approval eval</div> }));

const mocks = vi.hoisted(() => ({ prd: vi.fn(), myMemberships: vi.fn(), intentDiff: vi.fn(), prdVersions: vi.fn() }));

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
    specPrd: vi.fn(async () => null),
    prdFinalCheck: vi.fn(async () => ({ checks: [] })),
    myMemberships: mocks.myMemberships,
    updatePrd: vi.fn(),
  },
}));
vi.mock("@/lib/publicApi", () => ({ publicApi: { uploadAttachment: vi.fn() } }));

const { PrdView } = await import("@/features/prds/PrdView");
const clients: QueryClient[] = [];

async function show(status = "draft") {
  mocks.prd.mockResolvedValue({
    id: "GRPH-P1", title: "A PRD", status, version: "v1.1", linked: [], updated_at: "", created_at: "",
    project_id: "core", body: "## S1\n\nBuild it.",
  });
  mocks.myMemberships.mockResolvedValue([{ project_id: "core", access: "write" }]);
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  clients.push(qc);
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/prds/GRPH-P1"]}>
        <ProjectProvider>
          <Routes>
            <Route path="/prds/:id" element={<><PrdView /><Link to="/elsewhere">away</Link></>} />
            <Route path="/elsewhere" element={<div>elsewhere page</div>} />
          </Routes>
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await screen.findByTestId("prd-view");
}

async function showBrowser() {
  mocks.prd.mockResolvedValue({
    id: "GRPH-P1", title: "A PRD", status: "draft", version: "v1.1", linked: [], updated_at: "", created_at: "",
    project_id: "core", body: "## S1\n\nBuild it.",
  });
  mocks.myMemberships.mockResolvedValue([{ project_id: "core", access: "write" }]);
  window.history.replaceState({ idx: 0 }, "", "/elsewhere");
  window.history.pushState({ idx: 1 }, "", "/prds/GRPH-P1");
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  clients.push(qc);
  render(
    <QueryClientProvider client={qc}>
      <BrowserRouter>
        <ProjectProvider>
          <Routes>
            <Route path="/prds/:id" element={<><PrdView /><Link to="/elsewhere">away</Link></>} />
            <Route path="/elsewhere" element={<div>elsewhere page</div>} />
          </Routes>
        </ProjectProvider>
      </BrowserRouter>
    </QueryClientProvider>,
  );
  await screen.findByTestId("prd-view");
}

afterEach(async () => {
  cleanup();
  window.history.replaceState(null, "", "/");
  for (const qc of clients.splice(0)) {
    await qc.cancelQueries();
    qc.clear();
  }
});
beforeEach(() => {
  Object.values(mocks).forEach((m) => m.mockReset());
  mocks.intentDiff.mockResolvedValue(null);
  mocks.prdVersions.mockResolvedValue([]);
});

async function type(text: string) {
  const src = await screen.findByTestId("prd-source");
  fireEvent.change(src, { target: { value: text } });
}

describe("unsaved text", () => {
  it("is still there after Read and back, and Read says it is not saved", async () => {
    await show();
    await type("typed but unsaved");
    await userEvent.click(screen.getByTestId("prd-view-read"));
    expect(screen.getByTestId("prd-read-unsaved")).toHaveTextContent("Not saved yet");
    expect(screen.getByTestId("prd-read")).toHaveTextContent("typed but unsaved");
    await userEvent.click(screen.getByTestId("prd-view-edit"));
    expect((screen.getByTestId("prd-source") as HTMLTextAreaElement).value).toBe("typed but unsaved");
  });

  it("writes nothing to browser storage", async () => {
    const set = vi.spyOn(Storage.prototype, "setItem");
    await show();
    await type("typed but unsaved");
    await userEvent.click(screen.getByTestId("prd-view-read"));
    expect(set).not.toHaveBeenCalled();
    set.mockRestore();
  });
});

describe("leaving", () => {
  it("asks first with unsaved text, and Stay keeps it", async () => {
    await show();
    await type("typed but unsaved");
    await userEvent.click(screen.getByText("away"));
    expect(await screen.findByTestId("leave-dialog")).toBeInTheDocument();
    expect(screen.queryByText("elsewhere page")).toBeNull();
    await userEvent.click(screen.getByTestId("leave-stay"));
    expect(screen.queryByTestId("leave-dialog")).toBeNull();
    expect((screen.getByTestId("prd-source") as HTMLTextAreaElement).value).toBe("typed but unsaved");
  });

  it("Leave without saving goes on", async () => {
    await show();
    await type("typed but unsaved");
    await userEvent.click(screen.getByText("away"));
    await userEvent.click(await screen.findByTestId("leave-confirm"));
    expect(await screen.findByText("elsewhere page")).toBeInTheDocument();
  });

  it("asks nothing when there is no unsaved text", async () => {
    await show();
    await userEvent.click(screen.getByText("away"));
    expect(await screen.findByText("elsewhere page")).toBeInTheDocument();
    expect(screen.queryByTestId("leave-dialog")).toBeNull();
  });

  it("asks first on Back with unsaved text, Stay keeps it, Leave goes back", async () => {
    await showBrowser();
    await type("typed but unsaved");
    window.history.back();
    expect(await screen.findByTestId("leave-dialog")).toBeInTheDocument();
    expect(window.location.pathname).toBe("/prds/GRPH-P1");
    expect((screen.getByTestId("prd-source") as HTMLTextAreaElement).value).toBe("typed but unsaved");
    await userEvent.click(screen.getByTestId("leave-stay"));
    expect(screen.queryByTestId("leave-dialog")).toBeNull();
    expect((screen.getByTestId("prd-source") as HTMLTextAreaElement).value).toBe("typed but unsaved");
    window.history.back();
    await userEvent.click(await screen.findByTestId("leave-confirm"));
    await waitFor(() => expect(window.location.pathname).toBe("/elsewhere"));
    expect(await screen.findByText("elsewhere page")).toBeInTheDocument();
  });

  it("asks on Back after a Read switch, and Leave still leaves the page", async () => {
    await showBrowser();
    await type("typed but unsaved");
    await userEvent.click(screen.getByTestId("prd-view-read"));
    expect(screen.getByTestId("prd-read-unsaved")).toHaveTextContent("Not saved yet");
    window.history.back();
    expect(await screen.findByTestId("leave-dialog")).toBeInTheDocument();
    expect(screen.getByTestId("prd-read")).toHaveTextContent("typed but unsaved");
    await userEvent.click(screen.getByTestId("leave-confirm"));
    await waitFor(() => expect(window.location.pathname).toBe("/elsewhere"));
    expect(await screen.findByText("elsewhere page")).toBeInTheDocument();
  });

  it("asks the browser before the tab closes, only with unsaved text", async () => {
    await show();
    const quiet = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(quiet);
    expect(quiet.defaultPrevented).toBe(false);
    await type("typed but unsaved");
    const asks = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(asks);
    expect(asks.defaultPrevented).toBe(true);
  });
});

describe("a newer draft", () => {
  it("names the approved version and links to its text", async () => {
    mocks.intentDiff.mockResolvedValue({ governed: true, baseline_version: "1.0", pending: null, sections: [] });
    mocks.prdVersions.mockResolvedValue([{ id: 1, version: "1.0", date: "", note: "", body: "## Approved text", created_at: "" }]);
    await show();
    await userEvent.click(screen.getByTestId("prd-view-read"));
    expect(await screen.findByTestId("prd-newer-draft")).toHaveTextContent(
      "You are reading a draft of the next version. Version 1.0 is the approved one.",
    );
    await userEvent.click(screen.getByTestId("prd-open-approved"));
    expect(screen.getByTestId("prd-approved-text")).toHaveTextContent("Version 1.0");
    expect(screen.getByTestId("prd-approved-text")).toHaveTextContent("Approved text");
    await userEvent.click(screen.getByTestId("prd-back-to-draft"));
    expect(screen.getByTestId("prd-read")).toBeInTheDocument();
  });
});

/** GRPH-2711: on an approved PRD, the text editor, the visual editor and an approved
 *  chat proposal each refuse to change a diagram, name the rebaseline action, and
 *  leave the body hash unchanged. */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, Route, Routes } from "react-router-dom";

import { ProjectProvider } from "@/features/ProjectContext";

const FLOW = [
  "Intro line.",
  "",
  "```mermaid",
  "flowchart TD",
  "    A[Start]",
  "```",
  "",
  "After the diagram.",
].join("\n");

const SKETCH = JSON.stringify({
  shapes: [{ id: "a", kind: "rectangle", x: 0, y: 0, w: 40, h: 20, label: "Start", style: {} }],
  arrows: [],
});

const REFUSAL = "GRPH-P2 is approved: this diagram is part of its frozen baseline, so the change was refused and the body is unchanged. The PRD needs a rebaseline — call request_rebaseline (reason_type learning|scope-change|correction).";

const mocks = vi.hoisted(() => ({
  prd: vi.fn(),
  updatePrd: vi.fn(async () => ({})),
  apply: vi.fn(async (_id: string) => ({ status: "pending", result: REFUSAL })),
}));

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    myMemberships: vi.fn(async () => [{ project_id: "core", project_name: "Core", accent: "", role: "member", access: "write" }]),
    projects: vi.fn(async () => [{ id: "core", name: "Core", tag: "GRPH" }]),
    platform: vi.fn(async () => ({ effective_chat_provider: "anthropic" })),
    prd: mocks.prd,
    prdVersions: vi.fn(async () => []),
    grillState: vi.fn(async () => null),
    intentDiff: vi.fn(async () => null),
    prdRequests: vi.fn(async () => []),
    items: vi.fn(async () => []),
    prdRenumbers: vi.fn(async () => []),
    specPrd: vi.fn(async () => null),
    prdFinalCheck: vi.fn(async () => ({ checks: [] })),
    updatePrd: mocks.updatePrd,
    prdWatcherOptIn: vi.fn(async () => ({ prd: "GRPH-P2", opt_in: false, merge: false, can_set: false, reason: null })),
    requestRebaseline: vi.fn(),
    assistantProviders: vi.fn(async () => ({ providers: [] })),
    assistantThreads: vi.fn(async () => [{
      id: "th1", project_id: "core", entity_type: "prd", entity_id: "GRPH-P2",
      provider: "stub", model: "", title: "",
    }]),
    getAssistantThread: vi.fn(async () => ({
      id: "th1",
      project_id: "core",
      entity_type: "prd",
      entity_id: "GRPH-P2",
      provider: "stub",
      model: "",
      title: "",
      messages: [{
        id: "m1", seq: 1, role: "assistant", content: "Proposed a diagram change.",
        tool_calls: [], tool_results: [],
        proposed_actions: [{
          id: "pa-1",
          tool: "edit_diagram",
          summary: "Change the diagram in GRPH-P2",
          status: "pending",
          before: SKETCH,
          before_lang: "sketch",
          after: SKETCH.replace("Start", "Later"),
          after_lang: "sketch",
          diff: "--- before\n+++ after\n-Start\n+Later\n",
        }],
      }],
    })),
    applyAction: (id: string) => mocks.apply(id),
    rejectAction: vi.fn(async () => ({ status: "rejected" })),
    assistantStream: vi.fn(),
    createAssistantThread: vi.fn(),
    setThreadModel: vi.fn(),
  },
}));

vi.mock("@/lib/publicApi", () => ({ publicApi: { uploadAttachment: vi.fn() } }));

const { PrdView } = await import("@/features/prds/PrdView");

async function bodyHash(body: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(body));
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("").slice(0, 16);
}

function source(): HTMLTextAreaElement {
  return screen.getByTestId("prd-source") as HTMLTextAreaElement;
}

beforeAll(() => {
  Element.prototype.scrollTo = () => {};
});

beforeEach(() => {
  mocks.prd.mockReset();
  mocks.updatePrd.mockClear();
  mocks.apply.mockClear();
});

describe("approved diagrams", () => {
  it("refuses the text editor, the visual editor and an approved chat proposal, and the body hash is unchanged", async () => {
    // GRPH-3311: the assertions are sentinels (refusal text, rebaseline links, body
    // hash), but the walk renders Mermaid and mounts the assistant panel — real work
    // whose wall time scales with host load. The implicit 5s default test timeout read
    // load as failure; explicit budgets match the other Mermaid-path tests
    // (SpecReaderView, AssistantPanel: 15000 waits, 20000 test).
    mocks.prd.mockResolvedValue({
      id: "GRPH-P2", title: "Diagrams", status: "approved", version: "v1.0",
      linked: [], updated_at: "2026-12-01", project_id: "core",
      body: FLOW, created_at: "2026-11-01",
    });
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/prds/GRPH-P2?view=edit"]}>
          <ProjectProvider>
            <Routes>
              <Route path="/prds/:id" element={<PrdView />} />
            </Routes>
          </ProjectProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    await waitFor(() => expect(source()).toHaveValue(FLOW), { timeout: 5000 });
    const hash = await bodyHash(FLOW);
    const action = document.getElementById("request-rebaseline");
    expect(action).not.toBeNull();

    fireEvent.click(screen.getByTestId("diagram-add-node"));
    expect(source()).toHaveValue(FLOW);
    const visual = screen.getByTestId("diagram-block").parentElement as HTMLElement;
    const visualLink = within(visual).getByTestId("diagram-rebaseline");
    expect(visualLink.textContent).toBe("rebaseline");
    expect(visualLink.getAttribute("href")).toBe("/prds/GRPH-P2#request-rebaseline");

    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Open mermaid" }));
    const editor = screen.getByTestId("diagram-text-editor");
    expect(within(editor).getByTestId("diagram-rebaseline").getAttribute("href")).toBe("/prds/GRPH-P2#request-rebaseline");
    fireEvent.change(within(editor).getByTestId("diagram-source"), {
      target: { value: "flowchart TD\n    A[Later]" },
    });
    expect(within(editor).getByTestId("diagram-source")).toHaveValue("flowchart TD\n    A[Start]");
    await user.click(screen.getByTestId("diagram-close"));
    expect(source()).toHaveValue(FLOW);

    fireEvent.change(source(), { target: { value: FLOW.replace("A[Start]", "A[Later]") } });
    expect(source()).toHaveValue(FLOW);

    await user.click(screen.getByRole("button", { name: "Assistant" }));
    const approve = await screen.findByTestId("proposal-approve", {}, { timeout: 15000 });
    await user.click(approve);
    expect(mocks.apply).toHaveBeenCalledWith("pa-1");
    const said = await screen.findByTestId("diagram-proposal-refusal", {}, { timeout: 15000 });
    expect(said.textContent).toContain("request_rebaseline");
    expect(said.textContent).toContain("this diagram is part of its frozen baseline");
    const card = said.parentElement as HTMLElement;
    expect(within(card).getByTestId("diagram-rebaseline").getAttribute("href")).toBe("/prds/GRPH-P2#request-rebaseline");
    expect(screen.queryByText("applied")).toBeNull();

    await user.click(within(screen.getByTestId("prd-editor-tabs")).getByRole("button", { name: "Preview" }));
    await waitFor(() => expect(source()).toHaveValue(FLOW), { timeout: 5000 });
    expect(await bodyHash(source().value)).toBe(hash);
    expect(mocks.updatePrd).not.toHaveBeenCalled();

    fireEvent.change(source(), { target: { value: FLOW.replace("Intro line.", "Intro line!") } });
    expect(source().value).toContain("Intro line!");
    expect(source().value).toContain("A[Start]");
  }, 20000);
});

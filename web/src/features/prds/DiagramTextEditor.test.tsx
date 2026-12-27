import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ProjectProvider } from "@/features/ProjectContext";
import { diagramBlocks, DiagramTextSlot, replaceDiagramText } from "@/features/prds/DiagramTextEditor";

/** GRPH-2707: opening a diagram block in the PRD editor shows its text beside a preview
 *  that redraws as the text changes and shows the parse error in place. */

vi.mock("@/features/assistant/AssistantPanel", () => ({ AssistantPanel: () => <div>assistant panel</div> }));
vi.mock("@/features/prds/GrillPanel", () => ({ GrillPanel: () => <div>grill panel</div> }));
vi.mock("@/features/prds/ApprovalEval", () => ({ ApprovalEval: () => <div>approval eval</div> }));

const mocks = vi.hoisted(() => ({
  prd: vi.fn(),
  items: vi.fn(async () => []),
  prdRenumbers: vi.fn(async () => []),
  specPrd: vi.fn(async () => null),
  updatePrd: vi.fn(async () => ({})),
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
    items: mocks.items,
    prdRenumbers: mocks.prdRenumbers,
    specPrd: mocks.specPrd,
    updatePrd: mocks.updatePrd,
  },
}));

vi.mock("@/lib/publicApi", () => ({ publicApi: { uploadAttachment: vi.fn() } }));

const { PrdEditorView } = await import("@/features/prds/PrdEditorView");

function scene(label: string): string {
  return JSON.stringify({
    shapes: [{ id: "a", kind: "rectangle", x: 0, y: 0, w: 40, h: 20, label, style: null }],
    arrows: [],
  });
}

function sketchBody(label = "Start"): string {
  return ["Before the diagram.", "", "```sketch", scene(label), "```", "", "After the diagram."].join("\n");
}

async function show(body: string) {
  mocks.prd.mockResolvedValue({
    id: "GRPH-P2", title: "Diagrams", status: "draft", version: "v0.1",
    linked: [], updated_at: "2026-12-01", project_id: "core",
    body, created_at: "2026-11-01",
  });
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/prds/GRPH-P2"]}>
        <ProjectProvider>
          <Routes>
            <Route path="/prds/:id" element={<PrdEditorView />} />
          </Routes>
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await screen.findByTestId("prd-source");
}

beforeEach(() => {
  mocks.prd.mockReset();
  mocks.updatePrd.mockClear();
});

describe("opening a diagram block as text (GRPH-2707)", () => {
  it("does not offer a diagram when the body has none, including a plain code fence", async () => {
    await show("```ts\nconst x = 1\n```\n\nProse.");
    expect(screen.queryByTestId("open-diagram")).toBeNull();
    expect(screen.getByTestId("prd-source")).toHaveValue("```ts\nconst x = 1\n```\n\nProse.");
  });

  it("shows the text beside a preview that redraws on change and shows the parse error", async () => {
    await show(sketchBody());
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Open sketch" }));

    const editor = screen.getByTestId("diagram-text-editor");
    const preview = within(editor).getByTestId("diagram-preview");
    expect(within(editor).getByTestId("diagram-source")).toHaveValue(scene("Start"));
    expect(preview).toHaveTextContent("Start");
    expect(preview.querySelector("[data-testid=sketch-diagram]")).not.toBeNull();
    expect(within(editor).queryByTestId("diagram-parse-error")).toBeNull();
    // The rest of the document is not the thing beside the preview.
    expect(screen.queryByTestId("prd-source")).toBeNull();

    const source = within(editor).getByTestId("diagram-source");
    fireEvent.change(source, { target: { value: scene("Later") } });
    expect(within(editor).getByTestId("diagram-preview")).toHaveTextContent("Later");
    expect(within(editor).getByTestId("diagram-preview")).not.toHaveTextContent("Start");
    expect(within(editor).queryByTestId("diagram-parse-error")).toBeNull();

    fireEvent.change(within(editor).getByTestId("diagram-source"), { target: { value: "{" } });
    const error = within(editor).getByTestId("diagram-parse-error");
    expect(error).toHaveTextContent("did not render: the sketch is not valid JSON");
    expect(error).toHaveTextContent("{");
    expect(within(editor).queryByTestId("sketch-diagram")).toBeNull();

    await user.click(screen.getByTestId("diagram-close"));
    const doc = screen.getByTestId("prd-source");
    expect(doc).toHaveValue(["Before the diagram.", "", "```sketch", "{", "```", "", "After the diagram."].join("\n"));

    await user.click(screen.getByTestId("prd-save"));
    expect(mocks.updatePrd).toHaveBeenCalledWith(
      "GRPH-P2",
      { title: "Diagrams", body: (doc as HTMLTextAreaElement).value },
    );
  });

  it("shows a mermaid parse error in the preview", async () => {
    const body = ["```mermaid", "flowchart LR", "  A-->B", "```"].join("\n");
    await show(body);
    await userEvent.setup().click(screen.getByRole("button", { name: "Open mermaid" }));
    const editor = screen.getByTestId("diagram-text-editor");
    fireEvent.change(within(editor).getByTestId("diagram-source"), { target: { value: "nope" } });
    const error = await within(editor).findByTestId("diagram-parse-error", {}, { timeout: 15000 });
    expect(error).toHaveTextContent(/did not render/i);
    expect(error).toHaveTextContent("nope");
    expect(within(editor).queryByTestId("mermaid-diagram")).toBeNull();
  });
});

const EMPTY_FENCE = "a\n```mermaid\n```\nz";

function EmptyFenceHost({ initial }: { initial: string }) {
  const [body, setBody] = useState(initial);
  return (
    <div data-testid="held-body" data-body={body}>
      <DiagramTextSlot body={body} onBody={setBody}>
        <textarea data-testid="doc-source" value={body} readOnly />
      </DiagramTextSlot>
    </div>
  );
}

describe("an empty diagram fence stays a fence on the first keystroke", () => {
  it("splices a newline before the closer when the block is empty", () => {
    expect(replaceDiagramText(EMPTY_FENCE, 0, "x")).toBe("a\n```mermaid\nx\n```\nz");
    expect(diagramBlocks(replaceDiagramText(EMPTY_FENCE, 0, "x"))).toHaveLength(1);
    expect(diagramBlocks(replaceDiagramText(EMPTY_FENCE, 0, "x"))[0]?.text).toBe("x");
    // Clearing an empty fence, or editing one that already has a line, adds no extra newline.
    expect(replaceDiagramText(EMPTY_FENCE, 0, "")).toBe(EMPTY_FENCE);
    expect(replaceDiagramText("a\n```mermaid\nkeep\n```\nz", 0, "keep2")).toBe(
      "a\n```mermaid\nkeep2\n```\nz",
    );
    // The broken splice the bounce named is not a block: the closer no longer starts a line.
    expect(diagramBlocks("a\n```mermaid\nx```\nz")).toHaveLength(0);
  });

  it("keeps DiagramTextSlot open and leaves the rest of the document outside the fence", () => {
    render(<EmptyFenceHost initial={EMPTY_FENCE} />);
    fireEvent.click(screen.getByRole("button", { name: "Open mermaid" }));
    expect(screen.getByTestId("diagram-source")).toHaveValue("");
    expect(screen.queryByTestId("doc-source")).toBeNull();

    fireEvent.change(screen.getByTestId("diagram-source"), { target: { value: "x" } });

    expect(screen.getByTestId("diagram-text-editor")).toBeInTheDocument();
    expect(screen.getByTestId("diagram-source")).toHaveValue("x");
    expect(screen.queryByTestId("doc-source")).toBeNull();
    expect(screen.getByTestId("held-body")).toHaveAttribute("data-body", "a\n```mermaid\nx\n```\nz");

    fireEvent.click(screen.getByTestId("diagram-close"));
    expect(screen.getByTestId("doc-source")).toHaveValue("a\n```mermaid\nx\n```\nz");
  });
});

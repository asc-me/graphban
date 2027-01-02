import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ProjectProvider } from "@/features/ProjectContext";
import { diagramBlocks, DiagramTextSlot, replaceDiagramText } from "@/features/prds/DiagramTextEditor";
import { Markdown, parseSketch } from "@/lib/markdown";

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
    myMemberships: vi.fn(async () => [{ project_id: "core", project_name: "Core", accent: "", role: "member", access: "write" }]),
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
    prdFinalCheck: vi.fn(async () => ({ checks: [] })),
  },
}));

vi.mock("@/lib/publicApi", () => ({ publicApi: { uploadAttachment: vi.fn() } }));

const { PrdView } = await import("@/features/prds/PrdView");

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
      <MemoryRouter initialEntries={["/prds/GRPH-P2?view=edit"]}>
        <ProjectProvider>
          <Routes>
            <Route path="/prds/:id" element={<PrdView />} />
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

/** GRPH-3256: a note dragged on the board writes its position into the sketch text.
 *  Saving the document and reading it back draws the note where it was left. */
describe("a board note's drag survives a save and reload (GRPH-3256)", () => {
  const BOARD = JSON.stringify({
    shapes: [
      { id: "sec", kind: "rectangle", x: 0, y: 0, w: 300, h: 200, label: "Ideas", style: {} },
      { id: "n1", kind: "text", x: 20, y: 20, w: 80, h: 20, label: "Welcome", style: {} },
      { id: "n2", kind: "text", x: 200, y: 120, w: 80, h: 20, label: "Later", style: {} },
    ],
    arrows: [],
  });
  const DOC = ["Before the diagram.", "", "```sketch", BOARD, "```", "", "After the diagram."].join("\n");

  function drag(el: Element) {
    fireEvent.pointerDown(el, { clientX: 0, clientY: 0, pointerId: 1 });
    fireEvent.pointerMove(el, { clientX: 25, clientY: 4, pointerId: 1 });
    fireEvent.pointerUp(el, { clientX: 25, clientY: 4, pointerId: 1 });
  }

  it("drag, save, reload: the note is where it was left and nothing else moved", async () => {
    await show(DOC);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Open sketch" }));
    const editor = screen.getByTestId("diagram-text-editor");
    const preview = within(editor).getByTestId("diagram-preview");
    drag(preview.querySelector('[data-shape-id="n1"]')!);

    // The drag wrote the position into the fence text being edited, and only that note.
    const source = within(editor).getByTestId("diagram-source") as HTMLTextAreaElement;
    const parsed = parseSketch(source.value);
    expect(parsed.ok).toBe(true);
    if (!parsed.ok) return;
    expect(parsed.scene.shapes.find((s) => s.id === "n1")).toMatchObject({ x: 45, y: 24 });
    expect(parsed.scene.shapes.find((s) => s.id === "n2")).toMatchObject({ x: 200, y: 120 });
    expect(parsed.scene.shapes.find((s) => s.id === "sec")).toMatchObject({ x: 0, y: 0 });
    // The preview redraws from the written text.
    expect(preview.querySelector('[data-shape-id="n1"] text')!.getAttribute("x")).toBe("85");

    await user.click(screen.getByTestId("diagram-close"));
    const doc = screen.getByTestId("prd-source") as HTMLTextAreaElement;
    expect(doc.value.startsWith("Before the diagram.\n\n```sketch\n")).toBe(true);
    expect(doc.value.endsWith("\n```\n\nAfter the diagram.")).toBe(true);

    await user.click(screen.getByTestId("prd-save"));
    expect(mocks.updatePrd).toHaveBeenCalledWith("GRPH-P2", { title: "Diagrams", body: doc.value });

    // Reload: the saved body, read back, draws the note where it was left.
    cleanup();
    render(<Markdown source={doc.value} />);
    const text = screen.getByTestId("board-reader").querySelector('[data-shape-id="n1"] text')!;
    expect(text.getAttribute("x")).toBe("85"); // 45 + 80/2
    expect(text.getAttribute("y")).toBe("34"); // 24 + 20/2
  });

  function LockedHost({ initial, locked, readOnly }: { initial: string; locked?: boolean; readOnly?: boolean }) {
    const [body, setBody] = useState(initial);
    return (
      <div data-testid="held-body" data-body={body}>
        <MemoryRouter>
          <DiagramTextSlot
            body={body}
            onBody={setBody}
            diagramLocked={locked ? { prdId: "GRPH-P2" } : undefined}
            readOnly={readOnly}
          >
            <textarea data-testid="doc-source" value={body} readOnly />
          </DiagramTextSlot>
        </MemoryRouter>
      </div>
    );
  }

  it("a locked or read-only sketch keeps the drag in the reader; the text is not written", () => {
    for (const props of [{ locked: true }, { readOnly: true }]) {
      const { unmount } = render(<LockedHost initial={DOC} {...props} />);
      fireEvent.click(screen.getByRole("button", { name: "Open sketch" }));
      const preview = screen.getByTestId("diagram-preview");
      drag(preview.querySelector('[data-shape-id="n1"]')!);
      // The reader still shows the drag locally…
      expect(preview.querySelector('[data-shape-id="n1"] text')!.getAttribute("x")).toBe("85");
      // …but the document text is untouched.
      expect(screen.getByTestId("held-body")).toHaveAttribute("data-body", DOC);
      unmount();
    }
  });
});

describe("GRPH-3460 stack links", () => {
  it("adds a %% stack line for a chosen box and id, and nothing by name", async () => {
    const { addStackLink, boxIds } = await import("@/lib/diagram-edit");
    const text = "%% type: architecture\nflowchart LR\n  web[Web] --> api[API]\n";
    expect(boxIds(text)).toEqual(["web", "api"]);
    const once = addStackLink(text, "web", "web/");
    expect(once.endsWith("%% stack web: web/")).toBe(true);
    expect(addStackLink(once, "web", "api/").match(/%% stack web:/g)).toHaveLength(1);
    expect(text).not.toContain("%% stack");
  });
});

describe("security labels (GRPH-3461)", () => {
  it("writes and removes the boundary, data and link lines", async () => {
    const { setBoundary, setDataClasses, setLinkLabel } = await import("@/lib/diagram-edit");
    let t = "flowchart LR\na --> b";
    t = setBoundary(t, "edge", true);
    t = setBoundary(t, "edge", true);
    expect(t.match(/%% boundary edge/g)).toHaveLength(1);
    t = setDataClasses(t, "db", ["personal", "credentials"]);
    t = setLinkLabel(t, "a", "b", { auth: "session", transit: "tls" });
    t = setLinkLabel(t, "a", "b", { auth: "none", transit: "tls" });
    expect(t).toContain("%% data db: personal, credentials");
    expect(t).toContain("%% link a > b: auth=none, transit=tls");
    expect(t.match(/%% link a > b/g)).toHaveLength(1);
    t = setLinkLabel(setBoundary(setDataClasses(t, "db", []), "edge", false), "a", "b", {});
    expect(t).toBe("flowchart LR\na --> b");
  });
});


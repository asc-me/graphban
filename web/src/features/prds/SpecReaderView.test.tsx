import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ProjectProvider } from "@/features/ProjectContext";
import { drawingFamily, listedType, withTag } from "@/features/prds/diagramTypes";

/** GRPH-2998: the Spec reader's read-only views of a reference document and of the contract on
 *  a project link. Both draw the body through the shared Markdown component, so a Mermaid
 *  fence becomes a diagram, and a body that has not landed is said as that state. */

class NotFoundError extends Error {
  status = 404;
}

const mocks = vi.hoisted(() => ({
  specDocument: vi.fn(),
  linkContract: vi.fn(),
  putLinkContract: vi.fn(),
  startFlow: vi.fn(),
  putIdea: vi.fn(),
  myMemberships: vi.fn(),
  specLibrary: vi.fn(),
  acceptSpec: vi.fn(),
  putDraft: vi.fn(),
  linkSpec: vi.fn(),
}));

vi.mock("@/features/assistant/AssistantPanel", () => ({
  AssistantPanel: (p: { entityType: string; entityId: string; onApplied?: () => void }) => (
    <div data-testid="assistant-panel">
      <span data-testid="assistant-target">{p.entityType}:{p.entityId}</span>
      <button onClick={() => p.onApplied?.()}>apply</button>
    </div>
  ),
}));

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => [{ id: "core", name: "Core", tag: "GRPH" }]),
    ...mocks,
  },
}));

const { ContractReaderView, ReferenceReaderView, PrdSpecsPanel } = await import("@/features/prds/SpecReaderView");

const H = (c: string) => `sha256:${c.repeat(64)}`;
const MERMAID = ["```mermaid", "flowchart LR", "  Alert[Alert] --> Owner[Owner]", "```"].join("\n");
const BODY = ["# Runbook", "", "Who to call.", "", "## Paging", "", "Page the owner first.", "", MERMAID].join("\n");

function reference(over: Record<string, unknown> = {}) {
  return {
    id: "DOC-2", kind: "reference", title: "Runbook", version: 2, content_hash: H("b"), created_by: "key:Dana",
    sections: [{ heading: "", text: "# Runbook\n\nWho to call." }, { heading: "Paging", text: "Page the owner first." }],
    body_state: "stored", body: BODY,
    history: [
      { id: "DOC-1", version: 1, content_hash: H("a"), created_by: "key:Dana", current: false },
      { id: "DOC-2", version: 2, content_hash: H("b"), created_by: "key:Dana", current: true },
    ],
    ...over,
  };
}

function contract(over: Record<string, unknown> = {}) {
  return {
    attached: true, reason: "the contract on the link from partner to core", id: "DOC-9", version: 3,
    content_hash: H("c"), body: ["We answer within a day.", "", MERMAID].join("\n"), project_id: "core", link_id: "pjl_1",
    ...over,
  };
}

function show(path: string) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[path]}>
        <ProjectProvider>
          <Routes>
            <Route path="/prds" element={<div>specs list</div>} />
            <Route path="/prds/documents/:docId" element={<ReferenceReaderView />} />
            <Route path="/prds/contracts/:linkId" element={<ContractReaderView />} />
          </Routes>
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

async function expectMermaid(root: HTMLElement) {
  const diagram = await within(root).findByTestId("diagram-canvas", {}, { timeout: 15000 });
  expect(diagram.querySelector("svg")).not.toBeNull();
}

beforeEach(() => {
  for (const m of Object.values(mocks)) m.mockReset();
});

describe("reference document", () => {
  it("draws the body through Markdown, Mermaid block included, and names the kind and version", async () => {
    mocks.specDocument.mockResolvedValue(reference());
    show("/prds/documents/DOC-2");
    const reader = await screen.findByTestId("reference-reader");
    expect(mocks.specDocument).toHaveBeenCalledWith("core", "DOC-2");
    expect(screen.getByTestId("spec-reader-kind")).toHaveTextContent("Reference");
    expect(screen.getByTestId("reference-version")).toHaveTextContent("v2");
    expect(screen.getByTestId("hash-hash")).toHaveTextContent("bbbbbbbbbbbb");
    // Markdown, not raw text: the heading is a heading element and its `##` is gone.
    expect(within(reader).getByRole("heading", { name: "Paging" })).toBeInTheDocument();
    expect(reader).toHaveTextContent("Page the owner first.");
    await expectMermaid(reader);
    expect(screen.queryByTestId("reference-older")).not.toBeInTheDocument();
    // Read-only: nothing on the view writes.
    expect(within(reader).queryByRole("button", { name: /edit|save/i })).not.toBeInTheDocument();
  }, 20000);

  it("a mind map branch starts a flow from the version shown, not the newest (GRPH-3255)", async () => {
    const mindmap = ["```mermaid", "mindmap", "  root((Product))", "    Sign in", "      Email", "```"].join("\n");
    mocks.specDocument.mockResolvedValue(reference({
      id: "DOC-1", version: 1, content_hash: H("a"), body: mindmap, sections: [],
    }));
    // The start never settles: the control's navigation is not this test's subject.
    mocks.startFlow.mockReturnValue(new Promise(() => {}));
    show("/prds/documents/DOC-1");
    const reader = await screen.findByTestId("reference-reader");
    await within(reader).findByTestId("mindmap-reader");
    expect(within(reader).queryByTestId("start-flow")).not.toBeInTheDocument();
    await userEvent.click(within(reader).getByRole("button", { name: "Sign in" }));
    const control = within(reader).getByTestId("start-flow");
    expect(within(control).getByTestId("start-flow-kind")).toHaveAttribute("aria-label", "Diagram kind from Sign in");
    await userEvent.click(within(control).getByTestId("start-flow-go"));
    expect(mocks.startFlow).toHaveBeenCalledWith("core", { doc_id: "DOC-1", branch: "Sign in", kind: "user-flow" });
  });

  it("lists every version, newest first, and opens an older one at its own id", async () => {
    mocks.specDocument.mockImplementation(async (_pid: string, id: string) =>
      id === "DOC-1"
        ? reference({ id: "DOC-1", version: 1, content_hash: H("a"), body: "The first text." })
        : reference());
    show("/prds/documents/DOC-2");
    await screen.findByTestId("reference-reader");
    await userEvent.click(screen.getByText("history"));
    const rows = screen.getAllByTestId("reference-history-row");
    expect(rows.map((r) => r.textContent)).toEqual([
      expect.stringMatching(/^v2.*current.*shown$/),
      expect.stringMatching(/^v1.*Open$/),
    ]);
    await userEvent.click(within(rows[1]).getByRole("button", { name: "Open" }));
    expect(await screen.findByText("The first text.")).toBeInTheDocument();
    expect(mocks.specDocument).toHaveBeenLastCalledWith("core", "DOC-1");
    expect(screen.getByTestId("reference-version")).toHaveTextContent("v1");
    expect(screen.getByTestId("reference-older")).toHaveTextContent("This is v1. The newest version is v2.");
  });

  it("says a pending body is pending, and never draws it as an empty document", async () => {
    mocks.specDocument.mockResolvedValue(reference({ body_state: "pending", body: null, sections: [] }));
    show("/prds/documents/DOC-2");
    expect(await screen.findByTestId("body-pending")).toHaveTextContent("The body is pending");
    expect(screen.getByTestId("body-pending")).toHaveTextContent("This is not an empty spec.");
    expect(screen.queryByTestId("body-empty")).not.toBeInTheDocument();
    expect(screen.queryByTestId("body-absent")).not.toBeInTheDocument();
    // The version list is still there for a pending body.
    await userEvent.click(screen.getByText("history"));
    expect(screen.getAllByTestId("reference-history-row")).toHaveLength(2);
  });

  it("draws the row's sections when they do not rebuild the hash, and says that is what they are", async () => {
    mocks.specDocument.mockResolvedValue(reference({
      body_state: "unreadable", body: null,
      sections: [{ heading: "", text: "Intro." }, { heading: "Paging", text: `Page the owner first.\n\n${MERMAID}` }],
    }));
    show("/prds/documents/DOC-2");
    const sections = await screen.findByTestId("body-sections");
    expect(screen.getByTestId("body-unreadable")).toHaveTextContent("do not rebuild the row's hash");
    expect(within(sections).getByRole("heading", { name: "Paging" })).toBeInTheDocument();
    expect(sections).toHaveTextContent("Intro.");
    await expectMermaid(sections);
  }, 20000);

  it("says an unreadable row with no sections is a read failure, not a blank page", async () => {
    mocks.specDocument.mockResolvedValue(reference({ body_state: "unreadable", body: null, sections: [] }));
    show("/prds/documents/DOC-2");
    expect(await screen.findByTestId("body-unreadable")).toHaveTextContent("read failure, not an empty spec");
    expect(screen.queryByTestId("body-sections")).not.toBeInTheDocument();
  });

  it("says not found for a 404", async () => {
    mocks.specDocument.mockRejectedValueOnce(new NotFoundError("404"));
    show("/prds/documents/DOC-404");
    expect(await screen.findByTestId("spec-not-found")).toHaveTextContent("Reference document DOC-404 was not found.");
  });

  it("names a read that failed for another reason", async () => {
    mocks.specDocument.mockRejectedValueOnce(new Error(JSON.stringify({ detail: "the box is restarting" })));
    show("/prds/documents/DOC-2");
    expect(await screen.findByTestId("spec-not-found")).toHaveTextContent("could not be read (the box is restarting)");
  });
});

describe("system spec lifecycle (GRPH-3261)", () => {
  function specDoc(over: Record<string, unknown> = {}) {
    return reference({
      kind: "system_spec", slug: "auth-flow", title: "Auth flow",
      history: [
        { id: "DOC-1", version: 1, content_hash: H("a"), created_by: "key:Dana", current: false, status: "idea", spec_version: "0.1" },
        { id: "DOC-2", version: 2, content_hash: H("b"), created_by: "key:Dana", current: true, status: "idea", spec_version: "0.2" },
      ],
      ...over,
    });
  }

  it("reads an idea as an idea, with its spec number and the idea note", async () => {
    mocks.specDocument.mockResolvedValue(specDoc({ status: "idea", spec_version: "0.2", prd_id: null }));
    show("/prds/documents/DOC-2");
    await screen.findByTestId("reference-reader");
    expect(screen.getByTestId("spec-reader-kind")).toHaveTextContent("Idea");
    expect(screen.getByTestId("spec-lifecycle")).toHaveTextContent("idea");
    expect(screen.getByTestId("reference-version")).toHaveTextContent("0.2");
    expect(screen.getByTestId("reference-note")).toHaveTextContent("Idea. Agents never build from an idea.");
  });

  it("reads a draft as a draft, names its PRD, and says it locks on approval", async () => {
    mocks.specDocument.mockResolvedValue(specDoc({
      status: "draft", spec_version: "1.1", prd_id: "GRPH-P9",
      history: [
        { id: "DOC-1", version: 1, content_hash: H("a"), created_by: "key:Dana", current: false, status: "approved", spec_version: "1.0" },
        { id: "DOC-2", version: 2, content_hash: H("b"), created_by: "key:Dana", current: true, status: "draft", spec_version: "1.1" },
      ],
    }));
    show("/prds/documents/DOC-2");
    await screen.findByTestId("reference-reader");
    expect(screen.getByTestId("spec-reader-kind")).toHaveTextContent("Spec");
    expect(screen.getByTestId("spec-lifecycle")).toHaveTextContent("draft");
    expect(screen.getByTestId("reference-version")).toHaveTextContent("1.1");
    expect(screen.getByTestId("reference-note")).toHaveTextContent("Draft of GRPH-P9. Locks when its PRD is approved.");
    await userEvent.click(screen.getByText("history"));
    const rows = screen.getAllByTestId("reference-history-row");
    expect(rows[0]).toHaveTextContent("1.1");
    expect(within(rows[0]).getByTestId("spec-history-state")).toHaveTextContent("draft");
    expect(rows[1]).toHaveTextContent("1.0");
    expect(within(rows[1]).getByTestId("spec-history-state")).toHaveTextContent("approved");
  });

  it("reads a locked version as approved text that does not change, never as the system today", async () => {
    mocks.specDocument.mockResolvedValue(specDoc({ status: "approved", spec_version: "1.0", prd_id: "GRPH-P9" }));
    show("/prds/documents/DOC-2");
    await screen.findByTestId("reference-reader");
    expect(screen.getByTestId("spec-reader-kind")).toHaveTextContent("Spec");
    expect(screen.getByTestId("spec-lifecycle")).toHaveTextContent("locked");
    expect(screen.getByTestId("reference-version")).toHaveTextContent("1.0");
    // Approved and live are separate (P156): a locked version may be superseded or not
    // built yet, so the note says only that it is approved and does not change.
    const note = screen.getByTestId("reference-note");
    expect(note).toHaveTextContent("Locked. Approved text that does not change; a later PRD opens a new draft from it.");
    expect(note).not.toHaveTextContent(/as it is today|describes the system/i);
  });

  it("reads the generated Stack map as generated, never as an idea", async () => {
    mocks.specDocument.mockResolvedValue(specDoc({
      id: "stack", slug: "stack", title: "Stack map", status: "generated", spec_version: "",
      version: 0, prd_id: null,
      history: [{ id: "stack", version: 0, content_hash: H("b"), created_by: "", current: true, status: "generated", spec_version: "" }],
    }));
    show("/prds/documents/stack");
    await screen.findByTestId("reference-reader");
    expect(screen.getByTestId("spec-lifecycle")).toHaveTextContent("generated");
    expect(screen.getByTestId("reference-note")).toHaveTextContent("Generated. The current Stack map; nobody edits it.");
    expect(screen.getByTestId("reference-note")).not.toHaveTextContent("Idea.");
  });

  it("a server that sends no lifecycle is read as an idea, never as a state it did not say", async () => {
    mocks.specDocument.mockResolvedValue(specDoc());
    show("/prds/documents/DOC-2");
    await screen.findByTestId("reference-reader");
    expect(screen.getByTestId("spec-reader-kind")).toHaveTextContent("Idea");
    expect(screen.queryByTestId("spec-lifecycle")).not.toBeInTheDocument();
    expect(screen.getByTestId("reference-version")).toHaveTextContent("v2");
    expect(screen.getByTestId("reference-note")).toHaveTextContent("Idea. Agents never build from an idea.");
  });
});

describe("contract", () => {
  it("draws the contract through Markdown, Mermaid block included, with its version and owner", async () => {
    mocks.linkContract.mockResolvedValue(contract());
    show("/prds/contracts/pjl_1");
    const reader = await screen.findByTestId("contract-reader");
    expect(mocks.linkContract).toHaveBeenCalledWith("pjl_1");
    expect(screen.getByTestId("spec-reader-kind")).toHaveTextContent("Contract");
    expect(screen.getByTestId("contract-version")).toHaveTextContent("v3");
    expect(screen.getByTestId("hash-hash")).toHaveTextContent("cccccccccccc");
    expect(screen.getByTestId("contract-owner")).toHaveTextContent("This project owns the contract.");
    expect(reader).toHaveTextContent("We answer within a day.");
    await expectMermaid(reader);
    // GRPH-3014: the owner has the one write control, the editor; nothing else on the view writes.
    expect(within(reader).getByRole("button", { name: "Propose a change" })).toBeInTheDocument();
    expect(within(reader).getAllByRole("button", { name: /save|propose/i })).toHaveLength(1);
    // The version list: the read returns the governing version, and says that is all it returns.
    await userEvent.click(screen.getByText("history"));
    expect(screen.getByTestId("contract-history-row")).toHaveTextContent(/^v3.*governing$/);
    expect(screen.getByTestId("contract-history-note")).toHaveTextContent("governing version only");
  }, 20000);

  it("names the owning project when this project is the linking side", async () => {
    mocks.linkContract.mockResolvedValue(contract({ project_id: "partner" }));
    show("/prds/contracts/pjl_1");
    expect(await screen.findByTestId("contract-owner")).toHaveTextContent("partner owns the contract; this project reads it through the link.");
  });

  it("says a link with no contract has none, with the reason, never an empty contract", async () => {
    mocks.linkContract.mockResolvedValue(contract({
      attached: false, reason: "the link carries no contract", id: null, version: null, content_hash: null, body: null,
    }));
    show("/prds/contracts/pjl_1");
    expect(await screen.findByTestId("contract-absent")).toHaveTextContent("No contract is attached to this link: the link carries no contract.");
    expect(screen.queryByTestId("contract-version")).not.toBeInTheDocument();
    await userEvent.click(screen.getByText("history"));
    expect(screen.getByTestId("contract-history-none")).toBeInTheDocument();
  });

  it("says an attached contract with no text returned is a read failure", async () => {
    mocks.linkContract.mockResolvedValue(contract({ body: null }));
    show("/prds/contracts/pjl_1");
    expect(await screen.findByTestId("body-unreadable")).toHaveTextContent("the read returned no text");
  });

  it("says not found for a 404", async () => {
    mocks.linkContract.mockRejectedValueOnce(new NotFoundError("404"));
    show("/prds/contracts/pjl_gone");
    expect(await screen.findByTestId("spec-not-found")).toHaveTextContent("The contract on link pjl_gone was not found.");
  });

  it("the owner's edit is sent to the agents and needs signatures; nothing says saved (GRPH-3674)", async () => {
    mocks.linkContract.mockResolvedValue(contract());
    mocks.putLinkContract.mockResolvedValue({
      edited: false, reason: "sent", contract: contract(), filed: null, sent: true,
      needs_signatures: true, negotiation: { id: "neg_1", state: "running", turn_side: "from" },
    });
    show("/prds/contracts/pjl_1");
    const editor = await screen.findByTestId("contract-editor");
    const user = userEvent.setup();
    await user.click(within(editor).getByRole("button", { name: "Propose a change" }));
    const box = screen.getByLabelText("Contract text");
    expect(box).toHaveValue(contract().body);
    await user.clear(box);
    await user.type(box, "We answer within an hour.");
    expect(screen.queryByRole("button", { name: /save/i })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Send to the agents" }));
    expect(mocks.putLinkContract).toHaveBeenCalledWith("pjl_1", "We answer within an hour.");
    const result = await screen.findByTestId("contract-write-result");
    expect(result).toHaveTextContent(/Sent to the agents/);
    expect(result).toHaveTextContent(/signatures/);
    expect(result).not.toHaveTextContent(/saved/i);
  });

  it("the linking side's change is sent the same way, and nothing is filed (GRPH-3674)", async () => {
    mocks.linkContract.mockResolvedValue(contract({ project_id: "partner" }));
    mocks.putLinkContract.mockResolvedValue({
      edited: false, reason: "sent", contract: contract({ project_id: "partner" }), filed: null,
      sent: true, needs_signatures: true,
    });
    show("/prds/contracts/pjl_1");
    const propose = await screen.findByTestId("contract-propose");
    const user = userEvent.setup();
    await user.click(within(propose).getByRole("button", { name: "Propose a change" }));
    const box = screen.getByLabelText("Contract text");
    await user.clear(box);
    await user.type(box, "Answer within an hour.");
    await user.click(screen.getByRole("button", { name: "Send to the agents" }));
    expect(mocks.putLinkContract).toHaveBeenCalledWith("pjl_1", "Answer within an hour.");
    expect(await screen.findByTestId("contract-write-result")).toHaveTextContent(/needs both owners' signatures/);
  });

  it("says nothing was sent when the text is the contract already (GRPH-3674)", async () => {
    mocks.linkContract.mockResolvedValue(contract());
    mocks.putLinkContract.mockResolvedValue({
      edited: false, reason: "the contract is unchanged; nothing was sent", contract: contract(),
      filed: null, sent: false, needs_signatures: false, negotiation: null,
    });
    show("/prds/contracts/pjl_1");
    const editor = await screen.findByTestId("contract-editor");
    const user = userEvent.setup();
    await user.click(within(editor).getByRole("button", { name: "Propose a change" }));
    await user.click(screen.getByRole("button", { name: "Send to the agents" }));
    expect(await screen.findByTestId("contract-write-result")).toHaveTextContent("nothing was sent");
  });

  it("offers the owner a way to write the first contract on a link with none (GRPH-3014)", async () => {
    mocks.linkContract.mockResolvedValue(contract({
      attached: false, reason: "the link carries no contract", id: null, version: null, content_hash: null, body: null,
    }));
    show("/prds/contracts/pjl_1");
    expect(await screen.findByRole("button", { name: "Write contract" })).toBeInTheDocument();
    expect(screen.getByTestId("contract-absent")).toBeInTheDocument();
  });
});

describe("idea board positions (GRPH-3256)", () => {
  const SKETCH = {
    shapes: [
      { id: "n1", kind: "text", x: 20, y: 20, w: 80, h: 20, label: "Welcome", style: {} },
      { id: "n2", kind: "text", x: 200, y: 40, w: 80, h: 20, label: "Later", style: {} },
    ],
    arrows: [],
  };
  const IDEA_BODY = ["# Board", "", "Intro prose.", "", "```sketch", JSON.stringify(SKETCH), "```", "", "After prose."].join("\n");

  function ideaDoc(over: Record<string, unknown> = {}) {
    return reference({
      kind: "system_spec", slug: "board-idea", title: "Board idea",
      status: "idea", spec_version: "0.2", prd_id: null,
      body: IDEA_BODY, sections: [],
      history: [
        { id: "DOC-1", version: 1, content_hash: H("a"), created_by: "key:Dana", current: false, status: "idea", spec_version: "0.1" },
        { id: "DOC-2", version: 2, content_hash: H("b"), created_by: "key:Dana", current: true, status: "idea", spec_version: "0.2" },
      ],
      ...over,
    });
  }

  function savedRow() {
    return {
      id: "DOC-3", slug: "board-idea", title: "Board idea", status: "idea", prd_id: null,
      governing: false, version: 3, content_hash: H("c"), spec_version: "0.3", chunks: [],
    };
  }

  const drag = (el: Element, dx = 25, dy = 4) => {
    fireEvent.pointerDown(el, { clientX: 0, clientY: 0, pointerId: 1 });
    fireEvent.pointerMove(el, { clientX: dx, clientY: dy, pointerId: 1 });
    fireEvent.pointerUp(el, { clientX: dx, clientY: dy, pointerId: 1 });
  };

  const fenceScene = (body: string) => JSON.parse(body.split("```sketch\n")[1].split("\n```")[0]);

  it("drag, save, reload: the note is where it was left and the rest of the body is as written", async () => {
    let savedBody = "";
    mocks.putIdea.mockImplementation(async (_pid: string, req: { body: string }) => {
      savedBody = req.body;
      return savedRow();
    });
    mocks.specDocument.mockImplementation(async (_pid: string, id: string) =>
      id === "DOC-3"
        ? ideaDoc({
            id: "DOC-3", version: 3, spec_version: "0.3", content_hash: H("c"), body: savedBody,
            history: [
              { id: "DOC-2", version: 2, content_hash: H("b"), created_by: "key:Dana", current: false, status: "idea", spec_version: "0.2" },
              { id: "DOC-3", version: 3, content_hash: H("c"), created_by: "key:Dana", current: true, status: "idea", spec_version: "0.3" },
            ],
          })
        : ideaDoc());
    show("/prds/documents/DOC-2");
    const board = await screen.findByTestId("board-reader");
    expect(board.querySelector('[data-shape-id="n1"] text')!.getAttribute("x")).toBe("60");
    drag(board.querySelector('[data-shape-id="n1"]')!);
    expect(board.querySelector('[data-shape-id="n1"] text')!.getAttribute("x")).toBe("85");
    // A drag never writes on its own: every changed save is a new version.
    expect(mocks.putIdea).not.toHaveBeenCalled();
    await userEvent.click(screen.getByTestId("save-positions"));
    await waitFor(() => expect(mocks.putIdea).toHaveBeenCalledTimes(1));
    const req = mocks.putIdea.mock.calls[0][1];
    expect(req.base).toBe("0.2");
    expect(req.slug).toBe("board-idea");
    expect(req.title).toBe("Board idea");
    expect(savedBody.startsWith("# Board\n\nIntro prose.")).toBe(true);
    expect(savedBody.endsWith("After prose.")).toBe(true);
    // The reload draws the saved body: the note is where it was left, the other untouched.
    await waitFor(() => expect(screen.getByTestId("reference-version")).toHaveTextContent("0.3"), { timeout: 5000 });
    const reloaded = await screen.findByTestId("board-reader");
    expect(reloaded.querySelector('[data-shape-id="n1"] text')!.getAttribute("x")).toBe("85");
    expect(reloaded.querySelector('[data-shape-id="n1"] text')!.getAttribute("y")).toBe("34");
    expect(reloaded.querySelector('[data-shape-id="n2"] text')!.getAttribute("x")).toBe("240");
  }, 20000);

  it("a draft saved with mixed heading spacing reads back stored and keeps the board open (GRPH-3390)", async () => {
    const MIXED = ["## Rules", "- Pay once.", "", "## Flow", "", "```sketch", JSON.stringify(SKETCH), "```"].join("\n");
    let savedBody = "";
    mocks.putIdea.mockImplementation(async (_pid: string, req: { body: string }) => {
      savedBody = req.body;
      return savedRow();
    });
    mocks.specDocument.mockImplementation(async (_pid: string, id: string) =>
      // The server's real reply shape: the exact text as written, body_state stored.
      id === "DOC-3"
        ? ideaDoc({ id: "DOC-3", version: 3, spec_version: "0.3", content_hash: H("c"), body_state: "stored", body: savedBody })
        : ideaDoc({ body: MIXED }));
    show("/prds/documents/DOC-2");
    const board = await screen.findByTestId("board-reader");
    drag(board.querySelector('[data-shape-id="n1"]')!);
    await userEvent.click(screen.getByTestId("save-positions"));
    await waitFor(() => expect(mocks.putIdea).toHaveBeenCalledTimes(1));
    expect(savedBody.startsWith("## Rules\n- Pay once.\n\n## Flow\n\n```sketch")).toBe(true);
    await waitFor(() => expect(screen.getByTestId("reference-version")).toHaveTextContent("0.3"), { timeout: 5000 });
    expect(await screen.findByTestId("board-reader")).toBeInTheDocument();
    expect(screen.queryByText(/do not rebuild the row's hash/)).toBeNull();
  }, 20000);

  it("two drags and one save make one write with the right base, and only the sketch fence changes", async () => {
    mocks.putIdea.mockResolvedValue(savedRow());
    mocks.specDocument.mockResolvedValue(ideaDoc());
    show("/prds/documents/DOC-2");
    const board = await screen.findByTestId("board-reader");
    drag(board.querySelector('[data-shape-id="n1"]')!);
    drag(board.querySelector('[data-shape-id="n2"]')!, 10, 0);
    expect(mocks.putIdea).not.toHaveBeenCalled();
    await userEvent.click(screen.getByTestId("save-positions"));
    await waitFor(() => expect(mocks.putIdea).toHaveBeenCalledTimes(1));
    const req = mocks.putIdea.mock.calls[0][1];
    expect(req.base).toBe("0.2");
    const scene = fenceScene(req.body);
    expect(scene.shapes.find((s: { id: string }) => s.id === "n1")).toMatchObject({ x: 45, y: 24 });
    expect(scene.shapes.find((s: { id: string }) => s.id === "n2")).toMatchObject({ x: 210, y: 40 });
    expect(req.body.startsWith("# Board\n\nIntro prose.")).toBe(true);
    expect(req.body.endsWith("After prose.")).toBe(true);
  }, 20000);

  it("a stale base shows the refusal and keeps the moves for a save against the newer version", async () => {
    mocks.putIdea.mockRejectedValueOnce(new Error(JSON.stringify({ detail: "board-idea is at 0.3, not 0.2" })));
    mocks.specDocument.mockResolvedValue(ideaDoc());
    show("/prds/documents/DOC-2");
    const board = await screen.findByTestId("board-reader");
    drag(board.querySelector('[data-shape-id="n1"]')!);
    await userEvent.click(screen.getByTestId("save-positions"));
    expect(await screen.findByTestId("spec-error")).toHaveTextContent("board-idea is at 0.3, not 0.2");
    // The moves are kept: the note is still where it was dragged, and the action is still offered.
    expect(board.querySelector('[data-shape-id="n1"] text')!.getAttribute("x")).toBe("85");
    expect(screen.getByTestId("save-positions")).toBeInTheDocument();
    mocks.putIdea.mockResolvedValue(savedRow());
    await userEvent.click(screen.getByTestId("save-positions"));
    await waitFor(() => expect(mocks.putIdea).toHaveBeenCalledTimes(2));
    const scene = fenceScene(mocks.putIdea.mock.calls[1][1].body);
    expect(scene.shapes.find((s: { id: string }) => s.id === "n1")).toMatchObject({ x: 45, y: 24 });
  }, 20000);

  it("an older version offers no drag and makes no write", async () => {
    mocks.specDocument.mockResolvedValue(ideaDoc({ id: "DOC-1", version: 1, spec_version: "0.1", content_hash: H("a") }));
    show("/prds/documents/DOC-1");
    const board = await screen.findByTestId("board-reader");
    drag(board.querySelector('[data-shape-id="n1"]')!);
    expect(board.querySelector('[data-shape-id="n1"] text')!.getAttribute("x")).toBe("60");
    expect(screen.queryByTestId("save-positions")).not.toBeInTheDocument();
    expect(mocks.putIdea).not.toHaveBeenCalled();
    expect(screen.getByTestId("reference-older")).toBeInTheDocument();
  }, 20000);

  it("a locked version offers no drag and makes no write", async () => {
    mocks.specDocument.mockResolvedValue(ideaDoc({ status: "approved", spec_version: "1.0", prd_id: "GRPH-P9" }));
    show("/prds/documents/DOC-2");
    const board = await screen.findByTestId("board-reader");
    drag(board.querySelector('[data-shape-id="n1"]')!);
    expect(board.querySelector('[data-shape-id="n1"] text')!.getAttribute("x")).toBe("60");
    expect(screen.queryByTestId("save-positions")).not.toBeInTheDocument();
    expect(mocks.putIdea).not.toHaveBeenCalled();
  }, 20000);

  it("a PRD's draft, a reference document and an unreadable body offer no drag", async () => {
    mocks.specDocument.mockResolvedValue(ideaDoc({ status: "draft", spec_version: "1.1", prd_id: "GRPH-P9" }));
    show("/prds/documents/DOC-2");
    let board = await screen.findByTestId("board-reader");
    drag(board.querySelector('[data-shape-id="n1"]')!);
    expect(board.querySelector('[data-shape-id="n1"] text')!.getAttribute("x")).toBe("60");
    expect(screen.queryByTestId("save-positions")).not.toBeInTheDocument();
    cleanup();

    mocks.specDocument.mockResolvedValue(reference({ body: IDEA_BODY, sections: [] }));
    show("/prds/documents/DOC-2");
    board = await screen.findByTestId("board-reader");
    drag(board.querySelector('[data-shape-id="n1"]')!);
    expect(board.querySelector('[data-shape-id="n1"] text')!.getAttribute("x")).toBe("60");
    cleanup();

    // A body that is not stored: the sections are drawn, and they do not drag either.
    mocks.specDocument.mockResolvedValue(reference({
      body_state: "unreadable", body: null, sections: [{ heading: "", text: IDEA_BODY }],
    }));
    show("/prds/documents/DOC-2");
    board = await within(await screen.findByTestId("body-sections")).findByTestId("board-reader");
    drag(board.querySelector('[data-shape-id="n1"]')!);
    expect(board.querySelector('[data-shape-id="n1"] text')!.getAttribute("x")).toBe("60");
    expect(mocks.putIdea).not.toHaveBeenCalled();
  }, 20000);
});

describe("type menu (GRPH-3272)", () => {
  const FLOW = ["```mermaid", "flowchart TD", "  %% type: logic-flow", "  A --> B", "```"].join("\n");
  const spec = (over: Record<string, unknown> = {}) => reference({
    id: "DOC-S", kind: "system_spec", status: "idea", slug: "auth", spec_version: "0.1", title: "Auth",
    body: FLOW, sections: [],
    history: [{ id: "DOC-S", version: 1, content_hash: H("b"), created_by: "key:Dana", current: true }],
    ...over,
  });

  it("offers User flow, refuses Data model with a reason, and retags on change", async () => {
    mocks.specDocument.mockResolvedValue(spec());
    mocks.putIdea.mockReturnValue(new Promise(() => {}));
    show("/prds/documents/DOC-S");
    const menu = await screen.findByTestId("type-menu");
    const select = within(menu).getByRole("combobox", { name: "Diagram type" });
    expect(within(select).getByRole("option", { name: "User flow" })).not.toBeDisabled();
    expect(within(select).getByRole("option", { name: "Data model" })).toBeDisabled();
    expect(within(menu).getByTestId("type-menu-why")).toHaveTextContent(/Data model cannot be drawn as a flowchart/);
    await userEvent.selectOptions(select, "user-flow");
    expect(mocks.putIdea.mock.calls[0][1].body).toContain("%% type: user-flow");
    expect(mocks.putIdea.mock.calls[0][1].body).not.toContain("logic-flow");
  }, 20000);

  it("is off on a locked version", async () => {
    mocks.specDocument.mockResolvedValue(spec({ status: "approved", spec_version: "1.0" }));
    show("/prds/documents/DOC-S");
    const menu = await screen.findByTestId("type-menu");
    expect(within(menu).getByRole("combobox", { name: "Diagram type" })).toBeDisabled();
    expect(within(menu).getByTestId("type-menu-locked")).toBeInTheDocument();
  }, 20000);

  it("shows Mind map for an untagged mind map and refuses Freeform", async () => {
    mocks.specDocument.mockResolvedValue(spec({
      body: ["```mermaid", "mindmap", "  root((Topic))", "```"].join("\n"),
    }));
    show("/prds/documents/DOC-S");
    const menu = await screen.findByTestId("type-menu");
    const select = within(menu).getByRole("combobox", { name: "Diagram type" });
    expect(select).toHaveValue("mind-map");
    expect(within(select).getByRole("option", { name: "Freeform" })).toBeDisabled();
    expect(within(menu).getByTestId("type-menu-why")).toHaveTextContent(/a mind map is always Mind map/);
  }, 20000);

  it("shows Freeform for a tag nobody knows", async () => {
    mocks.specDocument.mockResolvedValue(spec({
      body: ["```mermaid", "flowchart TD", "  %% type: banana", "  A --> B", "```"].join("\n"),
    }));
    show("/prds/documents/DOC-S");
    const select = await screen.findByRole("combobox", { name: "Diagram type" });
    expect(select).toHaveValue("freeform");
  }, 20000);

  it("reads a settings-block flowchart as a flowchart and offers User flow", async () => {
    mocks.specDocument.mockResolvedValue(spec({
      body: ["```mermaid", "---", "title: X", "---", "flowchart TD", "  A --> B", "```"].join("\n"),
    }));
    show("/prds/documents/DOC-S");
    const menu = await screen.findByTestId("type-menu");
    const select = within(menu).getByRole("combobox", { name: "Diagram type" });
    expect(within(select).getByRole("option", { name: "User flow" })).not.toBeDisabled();
    expect(within(menu).getByTestId("type-menu-why")).not.toHaveTextContent(/cannot be drawn as a ---/);
  }, 20000);

  it("puts one type menu on each diagram and retags only the one changed", async () => {
    const body = [
      "```mermaid", "flowchart TD", "  %% type: logic-flow", "  A --> B", "```",
      "",
      "```mermaid", "sequenceDiagram", "  %% type: auth-flow", "  User->>Server: Hi", "```",
    ].join("\n");
    mocks.specDocument.mockResolvedValue(spec({ body }));
    mocks.putIdea.mockReturnValue(new Promise(() => {}));
    show("/prds/documents/DOC-S");
    expect(await screen.findAllByTestId("type-menu")).toHaveLength(1);
    await userEvent.click(screen.getAllByRole("tab")[1]);
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Diagram type 2" }), "logic-flow");
    await waitFor(() => expect(mocks.putIdea).toHaveBeenCalledTimes(1));
    const sent = mocks.putIdea.mock.calls[0][1].body as string;
    expect(sent).toContain("%% type: logic-flow");
    expect(sent.match(/%% type: logic-flow/g)?.length).toBe(2);
    expect(sent).not.toContain("auth-flow");
  }, 20000);

  it("saves unsaved board positions together with a type change", async () => {
    const SKETCH = {
      shapes: [{ id: "n1", kind: "text", x: 20, y: 20, w: 80, h: 20, label: "Welcome", style: {} }],
      arrows: [],
    };
    const body = [
      "```mermaid", "flowchart TD", "  %% type: logic-flow", "  A --> B", "```",
      "",
      "```sketch", JSON.stringify(SKETCH), "```",
    ].join("\n");
    mocks.specDocument.mockResolvedValue(spec({ body }));
    mocks.myMemberships.mockResolvedValue([{ project_id: "core", access: "write" }]);
    mocks.putIdea.mockReturnValue(new Promise(() => {}));
    show("/prds/documents/DOC-S");
    const tabs = await screen.findAllByRole("tab");
    await userEvent.click(tabs[1]);
    const board = await screen.findByTestId("board-reader");
    fireEvent.pointerDown(board.querySelector('[data-shape-id="n1"]')!, { clientX: 0, clientY: 0, pointerId: 1 });
    fireEvent.pointerMove(board.querySelector('[data-shape-id="n1"]')!, { clientX: 25, clientY: 4, pointerId: 1 });
    fireEvent.pointerUp(board.querySelector('[data-shape-id="n1"]')!, { clientX: 25, clientY: 4, pointerId: 1 });
    await userEvent.click(screen.getAllByRole("tab")[0]);
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Diagram type 1" }), "user-flow");
    await waitFor(() => expect(mocks.putIdea).toHaveBeenCalledTimes(1));
    const sent = mocks.putIdea.mock.calls[0][1].body as string;
    expect(sent).toContain("%% type: user-flow");
    const scene = JSON.parse(sent.split("```sketch\n")[1].split("\n```")[0]);
    expect(scene.shapes[0].x).toBe(45);
  }, 20000);
});

describe("diagram type helpers (GRPH-3272)", () => {
  it("skips a settings block, strips graph;, and tags after the drawing line", () => {
    const settings = ["---", "title: X", "---", "flowchart TD", "  A --> B"].join("\n");
    expect(drawingFamily(settings)).toBe("flowchart");
    expect(drawingFamily("graph; TD\n  A --> B")).toBe("flowchart");
    expect(listedType("mindmap\n  root((x))")).toBe("mind-map");
    expect(listedType("flowchart TD\n  %% type: banana\n  A --> B")).toBe("freeform");
    const tagged = withTag(settings, "user-flow");
    expect(tagged.split("\n")[0]).toBe("---");
    expect(tagged).toContain("flowchart TD\n  %% type: user-flow");
    expect(tagged.indexOf("%% type:")).toBeGreaterThan(tagged.indexOf("flowchart TD"));
  });
});

describe("reading one spec (GRPH-3273)", () => {
  const fenceOf = (type: string, first: string, extra = "") =>
    ["```mermaid", first, `  %% type: ${type}`, extra || "  A --> B", "```"].join("\n");
  const specDoc = (over: Record<string, unknown> = {}) => reference({
    id: "DOC-S", kind: "system_spec", status: "idea", slug: "auth", spec_version: "0.1", title: "Auth",
    history: [{ id: "DOC-S", version: 1, content_hash: H("b"), created_by: "key:Dana", current: true, status: "idea", spec_version: "0.1" }],
    ...over,
  });

  beforeEach(() => {
    mocks.specDocument.mockReset();
    mocks.specLibrary.mockReset();
    mocks.specLibrary.mockResolvedValue({ prds: [], preamble: null, documents: [], specs: [], ideas: [] });
    mocks.myMemberships.mockResolvedValue([{ project_id: "core", access: "write" }]);
  });

  it("shows one tab for each diagram, naming its type", async () => {
    const body = [
      fenceOf("user-flow", "flowchart TD"),
      fenceOf("auth-flow", "sequenceDiagram", "  A->>B: hi"),
      fenceOf("data-model", "erDiagram", "  USER ||--o{ ORDER : places"),
    ].join("\n\n");
    mocks.specDocument.mockResolvedValue(specDoc({ body }));
    show("/prds/documents/DOC-S");
    const tabs = await within(await screen.findByTestId("diagram-tabs")).findAllByRole("tab");
    expect(tabs.map((t) => t.textContent)).toEqual([
      "Diagram 1 · User flow", "Diagram 2 · Auth flow", "Diagram 3 · Data model",
    ]);
  }, 20000);

  it("clicking tab 2 shows diagram 2 and not diagram 1", async () => {
    const body = [
      fenceOf("user-flow", "flowchart TD", "  SignIn --> Done"),
      fenceOf("auth-flow", "sequenceDiagram", "  User->>Server: PayInvoice"),
      fenceOf("data-model", "erDiagram", "  USER ||--o{ ORDER : places"),
    ].join("\n\n");
    mocks.specDocument.mockResolvedValue(specDoc({ body }));
    show("/prds/documents/DOC-S");
    const reader = await screen.findByTestId("reference-reader");
    await waitFor(() => expect(reader).toHaveTextContent("SignIn"));
    expect(reader).not.toHaveTextContent("PayInvoice");
    const tabs = within(screen.getByTestId("diagram-tabs")).getAllByRole("tab");
    expect(tabs[1]).toHaveAttribute("aria-controls", "diagram-tabpanel");
    await userEvent.click(tabs[1]);
    await waitFor(() => expect(reader).toHaveTextContent("PayInvoice"));
    expect(reader).not.toHaveTextContent("SignIn");
    expect(screen.getByRole("tabpanel")).toHaveAttribute("aria-labelledby", "diagram-tab-1");
  }, 20000);

  it("scrolls the selected drawing, not the lead-in, on click and on keyboard", async () => {
    const lead = Array.from({ length: 12 }, (_, i) => `Lead paragraph ${i} sits before any drawing.`).join("\n\n");
    const body = [
      lead,
      fenceOf("user-flow", "flowchart TD", "  SignIn[SignIn] --> Done"),
      fenceOf("logic-flow", "flowchart TD", "  Pay[PayInvoice] --> Settled"),
    ].join("\n\n");
    const scrolled: Element[] = [];
    const spy = vi.spyOn(Element.prototype, "scrollIntoView").mockImplementation(function (this: Element) {
      scrolled.push(this);
    });
    try {
      mocks.specDocument.mockResolvedValue(specDoc({ body }));
      show("/prds/documents/DOC-S");
      const panel = await screen.findByRole("tabpanel");
      await waitFor(() => expect(panel).toHaveTextContent("SignIn"));
      expect(panel).toHaveTextContent("Lead paragraph 0");
      // Opening the page does not scroll. The lead stays in the panel, above the drawing.
      expect(scrolled).toEqual([]);

      await userEvent.click(within(screen.getByTestId("diagram-tabs")).getAllByRole("tab")[1]);
      await waitFor(() => expect(panel).toHaveTextContent("PayInvoice"));
      expect(panel).toHaveTextContent("Lead paragraph 0");
      expect(panel).not.toHaveTextContent("SignIn");
      const clicked = scrolled.at(-1);
      expect(clicked?.id).not.toBe("diagram-tabpanel");
      expect(clicked?.getAttribute("data-testid")).toBe("diagram-canvas");
      expect(clicked?.textContent ?? "").not.toContain("Lead paragraph");
      expect(panel.contains(clicked!)).toBe(true);

      scrolled.length = 0;
      within(screen.getByTestId("diagram-tabs")).getAllByRole("tab")[0].focus();
      await userEvent.keyboard("{Enter}");
      await waitFor(() => expect(panel).toHaveTextContent("SignIn"));
      const keyed = scrolled.at(-1);
      expect(keyed?.id).not.toBe("diagram-tabpanel");
      expect(keyed?.getAttribute("data-testid")).toBe("diagram-canvas");
      expect(keyed?.textContent ?? "").not.toContain("Lead paragraph");
      expect(panel).toHaveTextContent("Lead paragraph 11");
    } finally {
      spy.mockRestore();
    }
  }, 20000);

  const five: [string, Record<string, unknown>, unknown][] = [
    ["idea", { status: "idea" }, { specs: [] }],
    ["draft", { status: "draft", prd_id: "GRPH-P9" }, { specs: [] }],
    ["approved", { status: "approved" }, { specs: [{ slug: "auth", live: null, newer: [{ id: "DOC-S", spec_version: "1.0", status: "approved" }] }] }],
    ["live", { status: "approved" }, { specs: [{ slug: "auth", live: { id: "DOC-S", spec_version: "1.0" }, newer: [] }] }],
    ["superseded", { status: "approved" }, { specs: [{ slug: "auth", live: { id: "DOC-NEW", spec_version: "2.0" }, newer: [] }] }],
  ];
  it.each(five)("labels the version as %s", async (word, over, lib) => {
    mocks.specLibrary.mockResolvedValue({ prds: [], preamble: null, documents: [], ideas: [], ...(lib as object) });
    mocks.specDocument.mockResolvedValue(specDoc({ body: fenceOf("user-flow", "flowchart TD"), ...over }));
    show("/prds/documents/DOC-S");
    await screen.findByTestId("reference-reader");
    await waitFor(() => expect(screen.getByTestId("spec-version-state")).toHaveTextContent(word));
    cleanup();
  }, 20000);

  it("compares two versions as a text diff with both drawings", async () => {
    const v1 = specDoc({ id: "DOC-1", spec_version: "1.0", status: "approved", body: ["# Auth", "", fenceOf("user-flow", "flowchart TD", "  A --> B")].join("\n") });
    const v2 = specDoc({ id: "DOC-2", spec_version: "2.0", status: "draft", body: ["# Auth", "", fenceOf("user-flow", "flowchart TD", "  A --> C")].join("\n") });
    const history = [
      { id: "DOC-1", version: 1, content_hash: H("a"), created_by: "k", current: false, status: "approved", spec_version: "1.0" },
      { id: "DOC-2", version: 2, content_hash: H("b"), created_by: "k", current: true, status: "draft", spec_version: "2.0" },
    ];
    mocks.specDocument.mockImplementation(async (_p: string, id: string) => ({ ...(id === "DOC-1" ? v1 : v2), history }));
    show("/prds/documents/DOC-2");
    await screen.findByTestId("reference-reader");
    await userEvent.click(screen.getByText("history"));
    await userEvent.click(await screen.findByTestId("compare-run"));
    const diff = await screen.findByTestId("compare-text-diff");
    expect(diff).toHaveTextContent("- A --> B");
    expect(diff).toHaveTextContent("+ A --> C");
    expect(screen.getAllByTestId("compare-drawings")).toHaveLength(1);
  }, 20000);

  it("offers Link to a PRD and Accept as built on a typed idea, and neither on an idea-only one", async () => {
    mocks.specDocument.mockResolvedValue(specDoc({ body: fenceOf("user-flow", "flowchart TD") }));
    show("/prds/documents/DOC-S");
    const actions = await screen.findByTestId("idea-actions");
    expect(within(actions).getByText("Link to a PRD")).toBeInTheDocument();
    expect(within(actions).getByText("Accept as built")).toBeInTheDocument();
    cleanup();

    mocks.specDocument.mockResolvedValue(specDoc({ body: "```mermaid\nmindmap\n  root((x))\n```" }));
    show("/prds/documents/DOC-S");
    const note = await screen.findByTestId("idea-only-note");
    expect(note).toHaveTextContent(/diagram 1 is Mind map/);
    expect(screen.queryByText("Link to a PRD")).not.toBeInTheDocument();
    expect(screen.queryByText("Accept as built")).not.toBeInTheDocument();
  }, 20000);

  it("opens the accepted version after Accept as built, labelled live (GRPH-3391)", async () => {
    const idea = specDoc({ body: fenceOf("user-flow", "flowchart TD") });
    const live = specDoc({
      id: "DOC-LIVE", status: "approved", spec_version: "1.0", version_state: "live",
      body: fenceOf("user-flow", "flowchart TD"),
      history: [
        { id: "DOC-S", version: 1, content_hash: H("b"), created_by: "key:Dana", current: false, status: "idea", spec_version: "0.1" },
        { id: "DOC-LIVE", version: 2, content_hash: H("c"), created_by: "key:Dana", current: true, status: "approved", spec_version: "1.0", version_state: "live" },
      ],
    });
    mocks.specDocument.mockImplementation(async (_p: string, id: string) => (id === "DOC-LIVE" ? live : idea));
    mocks.acceptSpec.mockResolvedValue({ id: "DOC-LIVE", slug: "auth", status: "approved", spec_version: "1.0" });
    show("/prds/documents/DOC-S");
    await userEvent.click(await screen.findByTestId("idea-accept"));
    await userEvent.type(screen.getByLabelText("Commit the idea was written against"), "abc1234");
    await userEvent.click(screen.getByTestId("idea-accept-confirm"));
    await waitFor(() => expect(mocks.acceptSpec).toHaveBeenCalledWith("core", "auth", "abc1234"));
    await waitFor(() => expect(mocks.specDocument).toHaveBeenCalledWith("core", "DOC-LIVE"));
    expect(await screen.findByTestId("spec-version-state")).toHaveTextContent("live");
    expect(screen.getByTestId("reference-version")).toHaveTextContent("1.0");
    expect(screen.getByTestId("spec-reader-kind")).toHaveTextContent("Spec");
    expect(screen.queryByTestId("idea-actions")).not.toBeInTheDocument();
  }, 20000);

  it("a refused accept stays on the idea and shows the server's reason (GRPH-3391)", async () => {
    mocks.specDocument.mockResolvedValue(specDoc({ body: fenceOf("user-flow", "flowchart TD") }));
    mocks.acceptSpec.mockRejectedValue(new Error(JSON.stringify({ detail: "auth is unchanged from 1.0" })));
    show("/prds/documents/DOC-S");
    await userEvent.click(await screen.findByTestId("idea-accept"));
    await userEvent.type(screen.getByLabelText("Commit the idea was written against"), "abc1234");
    await userEvent.click(screen.getByTestId("idea-accept-confirm"));
    expect(await screen.findByRole("alert")).toHaveTextContent("auth is unchanged from 1.0");
    expect(screen.getByTestId("spec-reader-kind")).toHaveTextContent("Idea");
    expect(screen.getByTestId("reference-version")).toHaveTextContent("0.1");
    expect(screen.getByTestId("reference-note")).toHaveTextContent("Idea. Agents never build from an idea.");
    expect(mocks.specDocument).not.toHaveBeenCalledWith("core", "DOC-LIVE");
  }, 20000);

  function panel(facts: unknown, body = "") {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter>
          <ProjectProvider>
            <PrdSpecsPanel projectId="core" facts={facts as never} body={body} />
          </ProjectProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
  }
  const row = (over: Record<string, unknown>) => ({
    project: "core", slug: "auth", relation: "changes", base: null, version: "1.0",
    live_version: null, behind: 0, live: false, version_state: "approved", ...over,
  });

  it("lists changed specs, relied-on specs and mentioned ideas under separate headings", async () => {
    mocks.specLibrary.mockResolvedValue({
      prds: [], preamble: null, documents: [],
      specs: [{ slug: "auth", live: null, newer: [{ id: "DOC-S", spec_version: "1.0", status: "approved" }] }],
      ideas: [{ id: "IDEA-1", slug: "billing", title: "Billing idea", kind: "system_spec", version: 1, content_hash: H("a"), status: "idea" }],
    });
    panel({ specs: [row({}), row({ slug: "stack", relation: "relies", version: null, stack_state: "none", version_state: "" })] }, "see IDEA-1");
    expect(within(await screen.findByTestId("prd-specs-changes")).getByText(/auth 1.0/)).toBeInTheDocument();
    expect(within(screen.getByTestId("prd-specs-relies")).getByText(/stack/)).toBeInTheDocument();
    await waitFor(() => expect(within(screen.getByTestId("prd-specs-ideas")).getByText("Billing idea")).toBeInTheDocument());
    await waitFor(() => expect(screen.getByTestId("spec-readonly-note")).toHaveTextContent(/Read-only/));
  }, 20000);

  it.each([["stale", /last snapshot was used/], ["none", /No Stack map snapshot existed/]])(
    "says in words that the Stack map is %s", async (state, words) => {
      panel({ specs: [row({ slug: "stack", relation: "relies", stack_state: state })] });
      expect(await screen.findByTestId(`spec-stack-${state}`)).toHaveTextContent(words as RegExp);
    }, 20000);

  it("says a linked draft with an idea-only diagram blocks approval, naming it", async () => {
    mocks.specDocument.mockResolvedValue(specDoc({ id: "DOC-D", status: "draft", body: "```mermaid\nmindmap\n  root((x))\n```" }));
    panel({ specs: [], drafts: [{ id: "DOC-D", slug: "auth", title: "Auth", spec_version: "1.1", base: "1.0" }] });
    expect(await screen.findByTestId("prd-specs-changes")).toHaveTextContent(/auth 1.1/);
    expect(await screen.findByTestId("spec-draft-blocked")).toHaveTextContent(/cannot be approved yet.*diagram 1 \(Mind map/);
  }, 20000);

  it("opens a draft in the text, visual and chat editors", async () => {
    mocks.specDocument.mockResolvedValue(specDoc({
      status: "draft", prd_id: "GRPH-P9", body: fenceOf("user-flow", "flowchart TD"),
    }));
    mocks.myMemberships.mockResolvedValue([{ project_id: "core", access: "write" }]);
    show("/prds/documents/DOC-S");
    expect(await screen.findByTestId("draft-editors")).toBeInTheDocument();
    expect(screen.getByTestId("draft-source")).toBeInTheDocument();
    expect(screen.getByTestId("diagram-open-bar")).toBeInTheDocument();
    expect(screen.getByTestId("diagram-block")).toBeInTheDocument();
    await userEvent.click(screen.getByTestId("draft-pane-chat"));
    // GRPH-3389: one chat, and its target is the draft document, not the PRD.
    expect(screen.queryByTestId("draft-chat-note")).toBeNull();
    expect(screen.getByTestId("assistant-target")).toHaveTextContent("document:DOC-S");
    expect(screen.getByTestId("assistant-panel")).toBeInTheDocument();
    // GRPH-3395: the chat cell is a bounded flex column. Overflow on this cell is
    // what made the whole panel scroll and cut off the message box.
    const chatCell = screen.getByTestId("draft-pane-chat").parentElement!.parentElement!;
    expect(chatCell.className).toMatch(/\bflex\b/);
    expect(chatCell.className).toMatch(/\bmin-h-0\b/);
    expect(chatCell.className).toMatch(/\bflex-col\b/);
    expect(chatCell.className).not.toMatch(/overflow-y-auto/);
    const chatWrap = screen.getByTestId("assistant-panel").parentElement!;
    expect(chatWrap.className).toMatch(/\bflex\b/);
    expect(chatWrap.className).toMatch(/\bmin-h-0\b/);
    expect(chatWrap.className).toMatch(/\bflex-1\b/);
    expect(chatWrap.className).toMatch(/\bflex-col\b/);
    const pane = screen.getByTestId("draft-editors").parentElement!;
    expect(pane.className).toMatch(/\bflex\b/);
    expect(pane.className).toMatch(/\bflex-col\b/);
  }, 20000);

  it("an approved chat edit opens this PRD's newest draft, not another PRD's row (GRPH-3389)", async () => {
    const hist = [
      { id: "DOC-A", version: 2, content_hash: H("b"), created_by: "k", current: false, status: "draft", spec_version: "1.1", prd_id: "GRPH-PA", version_state: "draft" },
      { id: "DOC-B", version: 3, content_hash: H("c"), created_by: "k", current: true, status: "draft", spec_version: "1.2", prd_id: "GRPH-PB", version_state: "draft" },
      { id: "DOC-A2", version: 4, content_hash: H("d"), created_by: "k", current: false, status: "draft", spec_version: "1.3", prd_id: "GRPH-PA", version_state: "draft" },
    ];
    const before = specDoc({
      id: "DOC-A", status: "draft", prd_id: "GRPH-PA", body: fenceOf("user-flow", "flowchart TD"), history: hist.slice(0, 2) });
    const after = specDoc({
      id: "DOC-A", status: "draft", prd_id: "GRPH-PA", body: fenceOf("user-flow", "flowchart TD"), history: hist });
    mocks.specDocument.mockImplementation(async (_p: string, id: string) => (
      id === "DOC-A2" ? { ...after, id: "DOC-A2" } : mocks.specDocument.mock.calls.length > 2 ? after : before));
    show("/prds/documents/DOC-A");
    await screen.findByTestId("draft-editors");
    await userEvent.click(screen.getByTestId("draft-pane-chat"));
    await userEvent.click(screen.getByText("apply"));
    await waitFor(() => expect(mocks.specDocument).toHaveBeenLastCalledWith("core", "DOC-A2"));
  }, 20000);

  it("unsaved draft text is not lost to a chat edit: the chat asks to save first (GRPH-3389)", async () => {
    mocks.specDocument.mockResolvedValue(specDoc({
      status: "draft", prd_id: "GRPH-P9", body: fenceOf("user-flow", "flowchart TD") }));
    show("/prds/documents/DOC-S");
    const src = await screen.findByTestId("draft-source");
    fireEvent.change(src, { target: { value: "changed text" } });
    await userEvent.click(screen.getByTestId("draft-pane-chat"));
    expect(screen.getByTestId("draft-chat-unsaved")).toHaveTextContent(/Save the draft first/);
    expect(screen.queryByTestId("assistant-panel")).toBeNull();
  }, 20000);

  it("saving a draft with mixed heading spacing keeps the draft editor open (GRPH-3390)", async () => {
    const MIXED = ["## Rules", "- Pay once.", "", "## Flow", "", fenceOf("user-flow", "flowchart TD")].join("\n");
    const SAVED = MIXED + "\n## Notes\ntyped under the heading";
    mocks.myMemberships.mockResolvedValue([{ project_id: "core", access: "write" }]);
    mocks.specDocument.mockImplementation(async (_pid: string, id: string) =>
      specDoc({
        id, status: "draft", spec_version: id === "DOC-S2" ? "1.2" : "1.1", prd_id: "GRPH-P9",
        body_state: "stored", body: id === "DOC-S2" ? SAVED : MIXED,
        history: [
          { id: "DOC-1", version: 1, content_hash: H("a"), created_by: "k", current: false, status: "approved", spec_version: "1.0", version_state: "live", prd_id: "GRPH-P0" },
          { id, version: id === "DOC-S2" ? 3 : 2, content_hash: H(id === "DOC-S2" ? "c" : "b"), created_by: "k", current: true, status: "draft", spec_version: id === "DOC-S2" ? "1.2" : "1.1", version_state: "draft", prd_id: "GRPH-P9" },
        ],
      }));
    mocks.putDraft.mockResolvedValue({ id: "DOC-S2", slug: "auth-flow", spec_version: "1.2" });
    show("/prds/documents/DOC-S");
    const source = await screen.findByTestId("draft-source");
    expect(source).toHaveValue(MIXED);
    await userEvent.clear(source);
    await userEvent.type(source, SAVED);
    await userEvent.click(screen.getByTestId("save-draft"));
    await waitFor(() => expect(mocks.putDraft).toHaveBeenCalledTimes(1));
    expect(mocks.putDraft.mock.calls[0][1].body).toBe(SAVED);
    expect(await screen.findByTestId("draft-editors")).toBeInTheDocument();
    expect(screen.queryByText(/do not rebuild the row's hash/)).toBeNull();
  }, 20000);

  it("opens this PRD's draft even when another PRD holds a newer row of the spec", async () => {
    mocks.specDocument.mockResolvedValue(specDoc({
      id: "DOC-A", status: "draft", spec_version: "1.1", prd_id: "GRPH-PA",
      body: fenceOf("user-flow", "flowchart TD"),
      history: [
        { id: "DOC-1", version: 1, content_hash: H("a"), created_by: "k", current: false, status: "approved", spec_version: "1.0", version_state: "live", prd_id: "GRPH-P0" },
        { id: "DOC-A", version: 2, content_hash: H("b"), created_by: "k", current: false, status: "draft", spec_version: "1.1", version_state: "draft", prd_id: "GRPH-PA" },
        { id: "DOC-B", version: 3, content_hash: H("c"), created_by: "k", current: true, status: "draft", spec_version: "1.2", version_state: "draft", prd_id: "GRPH-PB" },
      ],
    }));
    show("/prds/documents/DOC-A");
    expect(await screen.findByTestId("draft-editors")).toBeInTheDocument();
  }, 20000);

  it("does not offer Link to a PRD when the tag does not fit the drawing", async () => {
    mocks.specDocument.mockResolvedValue(specDoc({
      body: ["```mermaid", "flowchart TD", "  %% type: data-model", "  A --> B", "```"].join("\n"),
    }));
    show("/prds/documents/DOC-S");
    const note = await screen.findByTestId("idea-only-note");
    expect(note).toHaveTextContent(/data-model|Data model/);
    expect(screen.queryByText("Link to a PRD")).not.toBeInTheDocument();
  }, 20000);

  it("links an idea to a chosen PRD", async () => {
    mocks.specLibrary.mockResolvedValue({
      prds: [{ id: "GRPH-P9", title: "Auth change", version: "v0.1", status: "draft", content_hash: H("a"), baseline_hash: null, baseline_version: null, sync_state: "clean", conflict: null }],
      preamble: null, documents: [], specs: [], ideas: [],
    });
    mocks.specDocument.mockResolvedValue(specDoc({ body: fenceOf("user-flow", "flowchart TD") }));
    mocks.linkSpec.mockResolvedValue({ id: "DOC-D" });
    show("/prds/documents/DOC-S");
    await userEvent.click(await screen.findByTestId("idea-link-prd"));
    await userEvent.selectOptions(screen.getByLabelText("PRD to link"), "GRPH-P9");
    await userEvent.click(screen.getByTestId("idea-link-confirm"));
    await waitFor(() => expect(mocks.linkSpec).toHaveBeenCalledWith("core", "auth", "GRPH-P9"));
  }, 20000);

  it("does not open another project's spec from this library", async () => {
    mocks.specLibrary.mockResolvedValue({
      prds: [], preamble: null, documents: [], ideas: [],
      specs: [{ slug: "auth", live: { id: "LOCAL-1", spec_version: "1.0" }, newer: [] }],
    });
    panel({ specs: [row({ project: "other", relation: "relies", id: "REMOTE-1" })] });
    expect(await screen.findByTestId("prd-specs-relies")).toHaveTextContent(/in other, read-only here/);
    expect(screen.queryByRole("link", { name: "Open" })).not.toBeInTheDocument();
  }, 20000);

  it("opens a superseded version from the id on the facts", async () => {
    panel({ specs: [row({ id: "DOC-OLD", version: "1.0", version_state: "superseded" })] });
    const open = await screen.findByRole("link", { name: "Open" });
    expect(open).toHaveAttribute("href", "/prds/documents/DOC-OLD");
  }, 20000);

  it("does not treat @doc:auth-flow as a mention of idea auth", async () => {
    mocks.specLibrary.mockResolvedValue({
      prds: [], preamble: null, documents: [], specs: [],
      ideas: [{ id: "IDEA-A", slug: "auth", title: "Auth idea", kind: "system_spec", version: 1, content_hash: H("a"), status: "idea" }],
    });
    panel({ specs: [] }, "see @doc:auth-flow");
    expect(await screen.findByTestId("prd-specs-ideas")).toHaveTextContent("None.");
  }, 20000);

  it("defaults Compare to the version before the one shown", async () => {
    const history = [
      { id: "DOC-1", version: 1, content_hash: H("a"), created_by: "k", current: false, status: "approved", spec_version: "1.0", version_state: "superseded" },
      { id: "DOC-2", version: 2, content_hash: H("b"), created_by: "k", current: false, status: "approved", spec_version: "2.0", version_state: "live" },
      { id: "DOC-3", version: 3, content_hash: H("c"), created_by: "k", current: true, status: "draft", spec_version: "2.1", version_state: "draft" },
    ];
    mocks.specDocument.mockImplementation(async (_p: string, id: string) => specDoc({
      id, status: id === "DOC-3" ? "draft" : "approved", spec_version: id === "DOC-1" ? "1.0" : id === "DOC-2" ? "2.0" : "2.1",
      body: fenceOf("user-flow", "flowchart TD"), history,
    }));
    show("/prds/documents/DOC-2");
    await screen.findByTestId("reference-reader");
    await userEvent.click(screen.getByText("history"));
    expect(await screen.findByLabelText("Compare from")).toHaveValue("DOC-1");
    expect(screen.getByLabelText("Compare to")).toHaveValue("DOC-2");
    expect(screen.getByTestId("compare-run")).not.toBeDisabled();
  }, 20000);

  it("labels History with live and superseded from the server", async () => {
    mocks.specDocument.mockResolvedValue(specDoc({
      status: "approved", spec_version: "2.0", version_state: "live",
      body: fenceOf("user-flow", "flowchart TD"),
      history: [
        { id: "DOC-1", version: 1, content_hash: H("a"), created_by: "k", current: false, status: "approved", spec_version: "1.0", version_state: "superseded" },
        { id: "DOC-S", version: 2, content_hash: H("b"), created_by: "k", current: true, status: "approved", spec_version: "2.0", version_state: "live" },
      ],
    }));
    show("/prds/documents/DOC-S");
    await screen.findByTestId("reference-reader");
    await userEvent.click(screen.getByText("history"));
    const states = (await screen.findAllByTestId("spec-history-state")).map((n) => n.textContent);
    expect(states).toEqual(expect.arrayContaining(["live", "superseded"]));
  }, 20000);
});

describe("typeRefusal article (GRPH-3579)", () => {
  it("says an for er and a for flowchart", async () => {
    const { typeRefusal } = await import("./diagramTypes");
    expect(typeRefusal("user-flow", "er")).toContain("as an er diagram");
    expect(typeRefusal("data-model", "flowchart")).toContain("as a flowchart diagram");
  });
});

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ProjectProvider } from "@/features/ProjectContext";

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
}));

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => [{ id: "core", name: "Core", tag: "GRPH" }]),
    ...mocks,
  },
}));

const { ContractReaderView, ReferenceReaderView } = await import("@/features/prds/SpecReaderView");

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
    expect(within(rows[1]).getByTestId("spec-history-state")).toHaveTextContent("locked");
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
    expect(within(reader).getByRole("button", { name: "Edit contract" })).toBeInTheDocument();
    expect(within(reader).queryByRole("button", { name: /save|propose/i })).not.toBeInTheDocument();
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

  it("shows the owner an editor that stores a version, and no \"Propose a change\" (GRPH-3014)", async () => {
    mocks.linkContract.mockResolvedValue(contract());
    mocks.putLinkContract.mockResolvedValue({
      edited: true, reason: "wrote contract version 4", contract: contract({ version: 4 }), filed: null,
    });
    show("/prds/contracts/pjl_1");
    const editor = await screen.findByTestId("contract-editor");
    expect(screen.queryByTestId("contract-propose")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Propose a change" })).not.toBeInTheDocument();
    const user = userEvent.setup();
    await user.click(within(editor).getByRole("button", { name: "Edit contract" }));
    const box = screen.getByLabelText("Contract text");
    expect(box).toHaveValue(contract().body);
    await user.clear(box);
    await user.type(box, "We answer within an hour.");
    await user.click(screen.getByRole("button", { name: "Save version" }));
    expect(mocks.putLinkContract).toHaveBeenCalledWith("pjl_1", "We answer within an hour.");
    expect(await screen.findByTestId("contract-write-result")).toHaveTextContent("wrote contract version 4.");
  });

  it("shows the linking side \"Propose a change\", which files a fix and names it, and no editor (GRPH-3014)", async () => {
    mocks.linkContract.mockResolvedValue(contract({ project_id: "partner" }));
    mocks.putLinkContract.mockResolvedValue({
      edited: false,
      reason: "a person on core cannot edit the contract; the change was filed on partner",
      contract: contract({ project_id: "partner" }),
      filed: { id: "PART-12", project_id: "partner", title: "Proposed contract change" },
    });
    show("/prds/contracts/pjl_1");
    const propose = await screen.findByTestId("contract-propose");
    expect(screen.queryByTestId("contract-editor")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Edit contract" })).not.toBeInTheDocument();
    const user = userEvent.setup();
    await user.click(within(propose).getByRole("button", { name: "Propose a change" }));
    expect(screen.getByText(/files your text as a fix on partner/)).toBeInTheDocument();
    const box = screen.getByLabelText("Proposed contract text");
    await user.clear(box);
    await user.type(box, "Answer within an hour.");
    await user.click(screen.getByRole("button", { name: "Send proposal" }));
    expect(mocks.putLinkContract).toHaveBeenCalledWith("pjl_1", "Answer within an hour.");
    expect(await screen.findByTestId("contract-write-result")).toHaveTextContent("filed PART-12 on partner.");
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

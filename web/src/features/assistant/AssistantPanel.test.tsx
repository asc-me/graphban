/** GRPH-2710: a diagram reply is an approve/reject card with before, after, and the text diff. */
import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeAll, expect, it, vi } from "vitest";

import { AssistantPanel } from "@/features/assistant/AssistantPanel";
import type { ProposedAction } from "@/lib/types";

const SKETCH = JSON.stringify({
  shapes: [
    { id: "start", kind: "rectangle", x: 8, y: 8, w: 80, h: 36, label: "Start", style: "" },
  ],
  arrows: [],
});

const AFTER = 'flowchart TD\n  start["Start"]\n  retry["Retry"]\n  start --> retry';

const DIFF = [
  "--- before",
  "+++ after",
  "@@ -1,3 +1,6 @@",
  " ```mermaid",
  '-  start["Start"]',
  '+  start["Start"]',
  '+  retry["Retry"]',
  "+  start --> retry",
  " ```",
].join("\n");

const change: ProposedAction = {
  id: "pa-change",
  tool: "edit_diagram",
  summary: "Convert the sketch in PRD-9 to a Mermaid flowchart",
  status: "pending",
  before: SKETCH,
  before_lang: "sketch",
  after: AFTER,
  after_lang: "mermaid",
  diff: DIFF,
};

const created: ProposedAction = {
  id: "pa-create",
  tool: "edit_diagram",
  summary: "Change the sketch diagram in PRD-9",
  status: "pending",
  before: "",
  before_lang: "",
  after: SKETCH,
  after_lang: "sketch",
  diff: "--- before\n+++ after\n+```sketch\n",
};

const textProposal: ProposedAction = {
  id: "pa-text",
  tool: "update_prd",
  summary: "Update PRD PRD-9: body",
  status: "pending",
  text_diff: "--- before\n+++ after\n-old line\n+new line",
};

const newItem: ProposedAction = {
  id: "pa-item",
  tool: "create_item",
  summary: "Create item: Follow up",
  status: "pending",
};

/** The cards the thread loads with. null is the default three pending cards. */
const loaded = vi.hoisted(() => ({ proposed: null as unknown[] | null }));

const calls = vi.hoisted(() => ({
  apply: vi.fn(async (_id: string) => ({ status: "applied", result: "updated" })),
  reject: vi.fn(async (_id: string) => ({ status: "rejected" })),
  revert: vi.fn(async (_id: string) => ({ status: "reverted", result: "undone" })),
}));

vi.mock("@/lib/api", () => ({
  api: {
    assistantProviders: vi.fn(async () => ({ providers: [] })),
    assistantThreads: vi.fn(async () => [{
      id: "th1", project_id: "core", entity_type: "prd", entity_id: "PRD-9",
      provider: "stub", model: "", title: "",
    }]),
    getAssistantThread: vi.fn(async () => ({
      id: "th1",
      project_id: "core",
      entity_type: "prd",
      entity_id: "PRD-9",
      provider: "stub",
      model: "",
      title: "",
      messages: [{
        id: "m1", seq: 1, role: "assistant", content: "Proposed the flowchart.",
        tool_calls: [], tool_results: [],
        proposed_actions: loaded.proposed ?? [change, created, newItem],
      }],
    })),
    applyAction: (id: string) => calls.apply(id),
    rejectAction: (id: string) => calls.reject(id),
    revertAction: (id: string) => calls.revert(id),
    assistantStream: vi.fn(),
    createAssistantThread: vi.fn(),
    setThreadModel: vi.fn(),
  },
}));

beforeAll(() => {
  // jsdom does not implement Element.scrollTo; the panel scrolls the transcript on each message.
  Element.prototype.scrollTo = () => {};
});

afterEach(() => {
  cleanup();
  loaded.proposed = null;
  calls.apply.mockClear();
  calls.reject.mockClear();
  calls.revert.mockClear();
  calls.apply.mockImplementation(async (_id: string) => ({ status: "applied", result: "updated" }));
  calls.revert.mockImplementation(async (_id: string) => ({ status: "reverted", result: "undone" }));
});

it("shows the diagram before and after, the text diff, and approve or reject", async () => {
  const user = userEvent.setup();
  render(<AssistantPanel entityType="prd" entityId="PRD-9" projectId="core" />);

  const cards = await screen.findAllByTestId("diagram-proposal");
  expect(cards).toHaveLength(2);

  // Approve and reject sit on the proposal card, beside the diagram, not inside it.
  const changed = cards[0].parentElement as HTMLElement;
  const before = within(changed).getByTestId("diagram-before");
  const sketch = within(before).getByTestId("sketch-diagram");
  expect(sketch.textContent).toContain("Start");
  const after = await within(changed).findByTestId("diagram-canvas", {}, { timeout: 15000 });
  expect(after.querySelector("svg")).not.toBeNull();
  expect(after.textContent).toContain("Retry");
  expect(within(changed).getByTestId("diagram-diff").textContent).toContain('retry["Retry"]');

  const added = cards[1].parentElement as HTMLElement;
  expect(within(added).getByTestId("diagram-before-empty").textContent).toBe("No diagram in the body yet.");
  expect(within(added).getByTestId("sketch-diagram").textContent).toContain("Start");
  expect(within(added).getByTestId("diagram-diff").textContent).toContain("```sketch");

  await user.click(within(changed).getByTestId("proposal-approve"));
  expect(calls.apply).toHaveBeenCalledWith("pa-change");
  expect(within(changed).getByText("applied")).toBeTruthy();

  await user.click(within(added).getByTestId("proposal-reject"));
  expect(calls.reject).toHaveBeenCalledWith("pa-create");
  expect(within(added).getByText("rejected")).toBeTruthy();
}, 20000);

it("GRPH-3396: a text proposal shows its diff in a scrolling block before Approve", async () => {
  loaded.proposed = [textProposal];
  render(<AssistantPanel entityType="prd" entityId="PRD-9" projectId="core" />);
  const diff = await screen.findByTestId("text-diff");
  expect(diff.textContent).toContain("+new line");
  expect(diff.className).toContain("overflow-auto");
  const card = diff.parentElement as HTMLElement;
  expect(within(card).getByTestId("proposal-approve")).toBeTruthy();
});

it("GRPH-3397: a pending update_spec_draft card shows the section diff before Approve", async () => {
  loaded.proposed = [
    {
      id: "pa-spec",
      tool: "update_spec_draft",
      summary: "Change spec draft section: Tokens",
      status: "pending",
      text_diff: "--- before\n+++ after\n-Use the teal accent.\n+Use the amber accent.",
    },
  ];
  render(<AssistantPanel entityType="document" entityId="doc-1" projectId="core" />);
  const diff = await screen.findByTestId("text-diff");
  expect(diff.textContent).toContain("+Use the amber accent.");
  const card = diff.parentElement as HTMLElement;
  expect(within(card).getByTestId("proposal-approve")).toBeTruthy();
});

it("offers Undo only for a spec draft's text and diagram edits (GRPH-3389)", async () => {
  const user = userEvent.setup();
  // An item or PRD edit has no 'saved again since' check on the server, so no Undo there.
  const prd = render(<AssistantPanel entityType="prd" entityId="PRD-9" projectId="core" />);
  let cards = await screen.findAllByTestId("diagram-proposal");
  let changed = cards[0].parentElement as HTMLElement;
  await user.click(within(changed).getByTestId("proposal-approve"));
  expect(await within(changed).findByText("applied")).toBeTruthy();
  expect(screen.queryByTestId("proposal-undo")).toBeNull();
  prd.unmount();

  render(<AssistantPanel entityType="document" entityId="DOC-S" projectId="core" />);
  cards = await screen.findAllByTestId("diagram-proposal");
  changed = cards[0].parentElement as HTMLElement;
  await user.click(within(changed).getByTestId("proposal-approve"));
  expect(await within(changed).findByText("applied")).toBeTruthy();
  expect(within(changed).getByTestId("proposal-undo")).toBeTruthy();
  // A write that cannot be put back (a created item, a memory) has no Undo on a draft either.
  const item = (await screen.findByText("Create item: Follow up")).parentElement as HTMLElement;
  await user.click(within(item).getByTestId("proposal-approve"));
  expect(await within(item).findByText("applied")).toBeTruthy();
  expect(within(item).queryByTestId("proposal-undo")).toBeNull();
}, 20000);

it("a reloaded draft thread shows an applied card as applied, with Undo and no Approve (GRPH-3389)", async () => {
  // An approved draft edit opens the new version, which loads the thread again. The
  // server sends each card's status as it is now, not as it was when the turn ended.
  loaded.proposed = [{ ...change, status: "applied" }, created];
  render(<AssistantPanel entityType="document" entityId="DOC-S2" projectId="core" />);
  const cards = await screen.findAllByTestId("diagram-proposal");
  const done = cards[0].parentElement as HTMLElement;
  expect(within(done).getByText("applied")).toBeTruthy();
  expect(within(done).getByTestId("proposal-undo")).toBeTruthy();
  expect(within(done).queryByTestId("proposal-approve")).toBeNull();
  const open = cards[1].parentElement as HTMLElement;
  expect(within(open).getByTestId("proposal-approve")).toBeTruthy();
  expect(within(open).queryByTestId("proposal-undo")).toBeNull();
}, 20000);

it("shows the server's reason when apply or undo is refused (GRPH-3389)", async () => {
  const user = userEvent.setup();
  calls.apply.mockImplementation(async () => ({
    status: "pending",
    result: "DOC-S is not a draft (approved): its text is not edited here, so the change was refused and the document is unchanged.",
  }));
  render(<AssistantPanel entityType="document" entityId="DOC-S" projectId="core" />);
  const cards = await screen.findAllByTestId("diagram-proposal");
  const changed = cards[0].parentElement as HTMLElement;
  await user.click(within(changed).getByTestId("proposal-approve"));
  const said = await within(changed).findByTestId("diagram-proposal-refusal");
  expect(said.textContent).toContain("not a draft");
  expect(within(changed).queryByText("applied")).toBeNull();

  calls.apply.mockImplementation(async () => ({ status: "applied", result: "updated" }));
  calls.revert.mockImplementation(async () => ({
    status: "applied",
    result: "not undone: the draft was saved again after this change, and undoing would drop that later save. Edit the newest version instead.",
  }));
  await user.click(within(changed).getByTestId("proposal-approve"));
  expect(await within(changed).findByText("applied")).toBeTruthy();
  await user.click(within(changed).getByTestId("proposal-undo"));
  const undoSaid = await within(changed).findByTestId("diagram-proposal-refusal");
  expect(undoSaid.textContent).toContain("saved again");
}, 20000);

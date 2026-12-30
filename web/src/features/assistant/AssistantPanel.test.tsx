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

const calls = vi.hoisted(() => ({
  apply: vi.fn(async (_id: string) => ({ status: "applied", result: "updated" })),
  reject: vi.fn(async (_id: string) => ({ status: "rejected" })),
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
        proposed_actions: [change, created, textProposal],
      }],
    })),
    applyAction: (id: string) => calls.apply(id),
    rejectAction: (id: string) => calls.reject(id),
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
  calls.apply.mockClear();
  calls.reject.mockClear();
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
  render(<AssistantPanel entityType="prd" entityId="PRD-9" projectId="core" />);
  const diff = await screen.findByTestId("text-diff");
  expect(diff.textContent).toContain("+new line");
  expect(diff.className).toContain("overflow-auto");
  const card = diff.parentElement as HTMLElement;
  expect(within(card).getByTestId("proposal-approve")).toBeTruthy();
});

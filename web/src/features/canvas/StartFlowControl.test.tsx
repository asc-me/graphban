/** GRPH-3255 — the control that starts a flow from a branch or a section: it sends the
 *  document, the label and the chosen kind, then opens the new idea. A refusal is said. */

import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { leave } from "@/features/canvas/DiagramCanvas";
import { StartFlowControl } from "@/features/canvas/StartFlowControl";

const mutateAsync = vi.fn();
let pending = false;
vi.mock("@/lib/queries", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/queries")>();
  return {
    ...actual,
    useStartFlow: () => ({ mutateAsync, isPending: pending }),
  };
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  mutateAsync.mockReset();
  pending = false;
});

function start(): void {
  fireEvent.click(screen.getByTestId("start-flow-go"));
}

describe("GRPH-3255: starting a flow", () => {
  it("sends the document, the branch and the chosen kind, then opens the new idea", async () => {
    mutateAsync.mockResolvedValue({ id: "DOC-9" });
    const to = vi.spyOn(leave, "to").mockImplementation(() => {});
    render(<StartFlowControl projectId="P1" docId="DOC-1" branch="Sign in" />);

    fireEvent.change(screen.getByTestId("start-flow-kind"), { target: { value: "architecture" } });
    start();

    await waitFor(() => expect(mutateAsync).toHaveBeenCalledWith({
      doc_id: "DOC-1", branch: "Sign in", kind: "architecture",
    }));
    await waitFor(() => expect(to).toHaveBeenCalledTimes(1));
    const url = to.mock.calls[0][0];
    expect(url).toContain("/prds/documents/DOC-9");
    expect(url).toContain("from="); // the way back to the map it came from
  });

  it("defaults to a user flow", async () => {
    mutateAsync.mockResolvedValue({ id: "DOC-9" });
    vi.spyOn(leave, "to").mockImplementation(() => {});
    render(<StartFlowControl projectId="P1" docId="DOC-1" branch="Sign in" />);
    start();
    await waitFor(() => expect(mutateAsync).toHaveBeenCalledWith({
      doc_id: "DOC-1", branch: "Sign in", kind: "user-flow",
    }));
  });

  it("a refused start says why and stays on the page", async () => {
    mutateAsync.mockRejectedValue(new Error(JSON.stringify({ detail: "no mind map branch or board section named 'Sign in'" })));
    const to = vi.spyOn(leave, "to").mockImplementation(() => {});
    render(<StartFlowControl projectId="P1" docId="DOC-1" branch="Sign in" />);
    start();
    await waitFor(() => expect(screen.getByTestId("start-flow-error").textContent)
      .toBe("no mind map branch or board section named 'Sign in'"));
    expect(to).not.toHaveBeenCalled();
  });

  it("while the start is in flight the button waits and cannot be pressed again", () => {
    pending = true;
    render(<StartFlowControl projectId="P1" docId="DOC-1" branch="Sign in" />);
    const button = screen.getByTestId("start-flow-go") as HTMLButtonElement;
    expect(button.disabled).toBe(true);
    expect(button.textContent).toBe("Starting…");
  });
});

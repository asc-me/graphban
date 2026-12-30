import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { GrillState } from "@/lib/types";

/** GRPH-3372: a grill held by something other than the four areas says what holds it. */
vi.mock("@/lib/api", () => ({ setActiveProjectId: vi.fn(), api: {} }));
const { GrillProgress } = await import("@/features/prds/GrillProgress");

const dim = { outcome: "resolved", note: "", turn_seq: 1, graded_by: "llm", question: "q" };
function state(held: string[]): GrillState {
  return {
    prd_id: "P1", turns: [], questions: 1, answers: 1, grilled: true,
    dimensions: { scope_edges: dim, failure_modes: dim, contracts: dim, open_decisions: dim },
    outstanding: [], deferred: [], complete: false, graded: true, ungraded_reason: "",
    stall: { answers_since_progress: 0, stalled: false, since_seq: 0 },
    outstanding_questions: held,
  } as GrillState;
}
function show(held: string[]) {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <GrillProgress state={state(held)} prdId="P1" />
    </QueryClientProvider>,
  );
}
afterEach(cleanup);

describe("GrillProgress holds", () => {
  it("lists a PRD-edit hold in the server's words and says it needs an edit", () => {
    show(["The PRD has no acceptance list."]);
    expect(screen.getByTestId("grill-holds")).toHaveTextContent("The PRD has no acceptance list.");
    expect(screen.getByText(/edit the PRD/i)).toBeInTheDocument();
  });
  it("lists a follow-up question without the edit note", () => {
    show(["Who may cancel a run?"]);
    expect(screen.getByTestId("grill-holds")).toHaveTextContent("Who may cancel a run?");
    expect(screen.queryByText(/edit the PRD/i)).toBeNull();
  });
  it("lists a cost hold and a spec hold", () => {
    show(["State it in **Goals**: a `--line` or `--drain` run has no single PRD", "A system spec this PRD owns cannot be locked: x"]);
    expect(screen.getAllByText(/edit the PRD/i)).toHaveLength(2);
  });
});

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

// The sentences `completion` actually appends (`prds.ACCEPTANCE_QUESTION`,
// `prds.DRAIN_COST_QUESTION` plus its section suffix, `documents.unlockable_drafts_hold`).
const ACCEPTANCE_HOLD =
  "What is this PRD's acceptance list (an `## Acceptance` section with one list item " +
  "per clause, each naming the section it accepts)?";
const DRAIN_COST_HOLD =
  "Which items does this per-cycle drain work read on a `--prd`, a `--line` and a " +
  "`--drain` run, and how many calls does each cost per cycle? " +
  "State it in **Goals**: a `--line` or `--drain` run has no single PRD, " +
  "so say what bounds the items read there.";
const SPEC_LOCK_HOLD = "A system spec this PRD owns cannot be locked: spec auth-flow is a stale draft";

describe("GrillProgress holds", () => {
  it("lists a PRD-edit hold in the server's words and says it needs an edit", () => {
    show([ACCEPTANCE_HOLD]);
    expect(screen.getByTestId("grill-holds")).toHaveTextContent(ACCEPTANCE_HOLD);
    expect(screen.getByText(/edit the PRD/i)).toBeInTheDocument();
  });
  it("lists a follow-up question without the edit note", () => {
    show(["Who may cancel a run?"]);
    expect(screen.getByTestId("grill-holds")).toHaveTextContent("Who may cancel a run?");
    expect(screen.queryByText(/edit the PRD/i)).toBeNull();
  });
  it("does not treat a mention of acceptance as a hold only an edit can clear", () => {
    show(["What acceptance criteria apply to cancellation?"]);
    expect(screen.getByTestId("grill-holds")).toHaveTextContent(
      "What acceptance criteria apply to cancellation?",
    );
    expect(screen.queryByText(/edit the PRD/i)).toBeNull();
  });
  it("does not treat a mention of a run mode or per-run as a cost hold", () => {
    show(["Who pays for a per-run `--line` or `--drain` pass?"]);
    expect(screen.getByTestId("grill-holds")).toHaveTextContent(
      "Who pays for a per-run `--line` or `--drain` pass?",
    );
    expect(screen.queryByText(/edit the PRD/i)).toBeNull();
  });
  it("lists a cost hold and a spec hold", () => {
    show([DRAIN_COST_HOLD, SPEC_LOCK_HOLD]);
    expect(screen.getByTestId("grill-holds")).toHaveTextContent(DRAIN_COST_HOLD);
    expect(screen.getByTestId("grill-holds")).toHaveTextContent(SPEC_LOCK_HOLD);
    expect(screen.getAllByText(/edit the PRD/i)).toHaveLength(2);
  });
});

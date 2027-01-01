// GRPH-P164 "Stage row" (GRPH-3517): total, marks and the most urgent state per stage.
import { cleanup, render, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { StageCells } from "@/features/live/StageCells";
import { type RoomTicket, stageUrgency, ticketStatusState } from "@/features/live/liveUtils";
import type { LiveUnheld } from "@/lib/types";

afterEach(() => cleanup());

let n = 0;
function ticket(over: Partial<RoomTicket> = {}): RoomTicket {
  n += 1;
  return {
    id: `CORE-${n}`, title: "t", status: "in_progress", stage: "build", held: true,
    holderId: "a", holderLabel: "a", vendor: "anthropic", model: "opus", builder: null,
    reviewer: null, bounces: 0, escalated: false, blocked: false, questionState: null,
    sortOrder: 0, number: n, prd: null, line: null, kind: null, ...over,
  };
}

const needsYou = { status: "blocked", blocked: true, questionState: "response_needed" } as const;

function cell(tickets: RoomTicket[], unheld?: LiveUnheld, stage = "build") {
  const { container } = render(<StageCells tickets={tickets} unheld={unheld} />);
  const el = container.querySelector<HTMLElement>(`[data-testid="stage-cell"][data-stage="${stage}"]`)!;
  const q = within(el);
  const phraseEl = q.getByTestId("stage-phrase");
  return {
    el,
    total: q.getByTestId("stage-count").textContent,
    marks: q.queryAllByTestId("stage-mark"),
    phrase: phraseEl.textContent,
    phraseEl,
  };
}

describe("Stage row", () => {
  it("two working and one needing a person: 3, three marks, 1 needs you, tinted", () => {
    const c = cell([ticket(), ticket(), ticket(needsYou)]);
    expect(c.total).toBe("3");
    expect(c.marks.map((m) => m.getAttribute("data-mark"))).toEqual(["square", "round", "round"]);
    expect(c.phrase).toBe("1 needs you");
    expect(c.el.className).toContain("bg-st-needs_you");
  });

  it.each(["backlog", "next", "in_progress", "review", "blocked"])(
    "an open question on a %s ticket that is not blocked still reads (GRPH-3639)",
    (status) => {
      const asks = ticket({ status, questionState: "response_needed" });
      expect(ticketStatusState(asks)).toBe("blocked_needs_you");
      expect(cell([asks]).phrase).toBe("1 needs you");
      expect(ticketStatusState(ticket({ status, questionState: "checking" }))).toBe("blocked_unstick");
    },
  );

  it("a done ticket never reads needs you, and one with no question reads as before", () => {
    expect(ticketStatusState(ticket({ status: "done", questionState: "response_needed" }))).toBe("done");
    expect(ticketStatusState(ticket({ status: "next" }))).toBe("next");
    expect(ticketStatusState(ticket({ status: "review" }))).toBe("in_review");
  });

  it("only waiting tickets read queued", () => {
    const c = cell([ticket({ status: "next" }), ticket({ status: "next" })]);
    expect(c.phrase).toBe("queued");
    expect(c.el.className).not.toContain("bg-st-needs_you");
  });

  it("a ticket waiting on another ticket reads 1 blocked and needs no person", () => {
    const c = cell([ticket(), ticket({ status: "blocked", blocked: true })]);
    expect(c.phrase).toBe("1 blocked");
    expect(c.el.getAttribute("data-state")).toBe("blocked");
    expect(c.el.className).not.toContain("bg-st-needs_you");
  });

  it.each([
    ["status", { status: "teleporting" }],
    ["status with a person wait", { status: "teleporting", blocked: true, questionState: "response_needed" as const }],
    ["question state", { questionState: "pondering" as unknown as RoomTicket["questionState"] }],
    ["object key as status", { status: "constructor" }],
  ])("an unknown %s renders as blocked", (_name, over) => {
    const t = ticket(over);
    expect(ticketStatusState(t)).toBe("blocked");
    expect(cell([t]).phrase).toBe("1 blocked");
  });

  it.each([
    ["working", ticket(), "working", "text-st-in_progress"],
    ["in review", ticket({ status: "review" }), "in review", "text-st-review"],
    ["unstick", ticket({ status: "blocked", blocked: true, questionState: "checking" }), "1 unstick", "text-st-unstick"],
  ])("keeps the %s word muted, with only its mark coloured", (_name, t, word, tone) => {
    const c = cell([t]);
    expect(c.phrase).toBe(word);
    expect(c.phraseEl.className).toContain("text-muted");
    expect(c.phraseEl.className).not.toContain(tone);
    expect(c.marks[0]!.className).toContain(tone);
  });

  it("a waiting ticket draws a hollow blue ring and the blue word queued", () => {
    const c = cell([ticket({ status: "next" })]);
    expect(c.phrase).toBe("queued");
    expect(c.phraseEl.className).toContain("text-st-next");
    const mark = c.marks[0]!;
    expect(mark).toHaveAttribute("data-hollow", "true");
    expect(mark.className).toContain("border-current");
    expect(mark.className).toContain("bg-transparent");
    expect(mark.className).not.toContain("bg-current");
    expect(mark.className).toContain("text-st-next");
  });

  it("orders needs you, unstick, escalated, blocked, in review, working, queued", () => {
    const all = [
      ticket(needsYou),
      ticket({ status: "blocked", blocked: true, questionState: "checking" }),
      ticket({ escalated: true }),
      ticket({ status: "blocked", blocked: true }),
      ticket({ status: "review" }),
      ticket(),
      ticket({ status: "next" }),
    ];
    expect(all.map((_, i) => stageUrgency(all.slice(i))!.state)).toEqual([
      "needs_you", "unstick", "escalated", "blocked", "in_review", "working", "queued",
    ]);
  });

  it("an empty stage renders 0 and a dash", () => {
    const c = cell([]);
    expect(c.total).toBe("0");
    expect(c.marks).toHaveLength(0);
    expect(c.phrase).toBe("—");
  });

  it("seven tickets draw five marks, the urgent one among them, and total 7", () => {
    const c = cell([...Array.from({ length: 6 }, () => ticket()), ticket(needsYou)]);
    expect(c.total).toBe("7");
    expect(c.marks).toHaveLength(5);
    expect(c.marks[0]!.getAttribute("data-state")).toBe("needs_you");
  });

  it("adds the room's unheld total to the held tickets", () => {
    const unheld: LiveUnheld = { cap: 25, tickets: [], totals: { build: { total: 4, backlog: 4 } } };
    const held = cell([ticket()], unheld);
    expect(held.total).toBe("5");
    expect(held.marks).toHaveLength(5);
    expect(held.phrase).toBe("working");
    cleanup();
    const backlogOnly = cell([], unheld);
    expect(backlogOnly.total).toBe("4");
    expect(backlogOnly.phrase).toBe("queued");
  });
});

import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { TICKET_STATUS_STATES, TicketStatus, ticketStatusWord } from "./TicketStatus";

afterEach(() => cleanup());

const WORDS: Record<string, string> = {
  working: "working",
  in_review: "in review",
  next: "next",
  queued: "queued #3",
  blocked_unstick: "blocked (unstick on it)",
  blocked_needs_you: "blocked (needs you)",
  escalated: "escalated",
  loaded: "loaded",
  done: "done",
};

const SQUARE = new Set(["blocked_unstick", "blocked_needs_you", "done"]);

describe("TicketStatus", () => {
  it.each(TICKET_STATUS_STATES)("renders %s with one mark and its word", (state) => {
    render(<TicketStatus state={state} position={3} />);
    const el = screen.getByTestId("ticket-status");
    expect(screen.getAllByTestId("ticket-status-mark")).toHaveLength(1);
    expect(screen.getByText(WORDS[state]!)).toBeTruthy();
    expect(el.getAttribute("data-mark")).toBe(SQUARE.has(state) ? "square" : "round");
  });

  it("only needs-you pulses", () => {
    for (const state of TICKET_STATUS_STATES) {
      const { container, unmount } = render(<TicketStatus state={state} />);
      expect(container.querySelectorAll(".kit-pulse").length, state).toBe(state === "blocked_needs_you" ? 1 : 0);
      unmount();
    }
  });

  it("queued without a position reads plain 'queued'", () => {
    expect(ticketStatusWord("queued")).toBe("queued");
    expect(ticketStatusWord("queued", 1)).toBe("queued #1");
  });
});

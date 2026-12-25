import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { TicketChip } from "./TicketChip";

afterEach(() => cleanup());

const PARTS = ["agent-face", "ticket-chip-id", "ticket-chip-release", "ticket-chip-crit", "ticket-chip-bounces", "ticket-chip-box"];

describe("TicketChip", () => {
  it("renders every part when all are given", () => {
    render(
      <TicketChip
        face={{ vendor: "claude-code", model: "opus", issueType: "bug" }}
        id="GRPH-12"
        release="B"
        crit
        bounces={2}
        box="mini-1"
      />,
    );
    for (const p of PARTS) expect(screen.getByTestId(p), p).toBeTruthy();
    expect(screen.getByText("GRPH-12")).toBeTruthy();
    expect(screen.getByText("CRIT")).toBeTruthy();
    expect(screen.getByTestId("ticket-chip-bounces").textContent).toContain("2");
    expect(screen.getByTestId("agent-face").getAttribute("data-fill")).toBe("issue:bug");
  });

  it("renders nothing for an empty chip but the chip itself", () => {
    render(<TicketChip />);
    for (const p of PARTS) expect(screen.queryByTestId(p), p).toBeNull();
  });

  it.each([
    ["face", { face: { vendor: "codex", model: "gpt-5" } }, "agent-face"],
    ["id", { id: "GRPH-1" }, "ticket-chip-id"],
    ["release", { release: "A" }, "ticket-chip-release"],
    ["crit", { crit: true }, "ticket-chip-crit"],
    ["bounces", { bounces: 1 }, "ticket-chip-bounces"],
    ["box", { box: "box-a" }, "ticket-chip-box"],
  ] as const)("renders %s alone", (_n, props, testId) => {
    render(<TicketChip {...props} />);
    for (const p of PARTS) {
      if (p === testId) expect(screen.getByTestId(p)).toBeTruthy();
      else expect(screen.queryByTestId(p), p).toBeNull();
    }
  });

  it("zero bounces is left out", () => {
    render(<TicketChip id="GRPH-1" bounces={0} />);
    expect(screen.queryByTestId("ticket-chip-bounces")).toBeNull();
  });
});

import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { SpecCause } from "@/lib/api";
import { type CauseActions, SpecCauseTag } from "@/features/prds/SpecCause";

afterEach(cleanup);

const cause = (over: Partial<SpecCause> = {}): SpecCause => ({
  gap: { kind: "part", key: "app:web" }, need: "spec", cause: "prompt_issue", tag: "Possible prompt issue",
  possible: true, confirmed: false, trail_hash: "h", decision: null, report_offer: null,
  trail: {
    status: "traced", range: { from: "a".repeat(40), to: "b".repeat(40) },
    tickets: [{ id: "GRPH-1", title: "add web" }],
    prd_section: { recorded: true, prd_id: "GRPH-P1", section: "The web", version: "1.0" },
    instructions: { recorded: false, reason: "gone" }, missing: ["instructions: the instructions were not recorded"],
  },
  ...over,
});

const actions = (): CauseActions => ({
  decide: vi.fn().mockResolvedValue({}),
  file: vi.fn().mockResolvedValue({ filed: true, item_id: "GRPH-9" }),
  report: vi.fn().mockResolvedValue({}),
});

describe("SpecCauseTag", () => {
  it("shows the tag, and opening it shows the trail in order with a missing step named", () => {
    render(<SpecCauseTag cause={cause()} />);
    expect(screen.queryByTestId("cause-trail")).toBeNull();
    fireEvent.click(screen.getByTestId("cause-tag"));
    expect(screen.getByTestId("cause-tag").textContent).toBe("Possible prompt issue");
    const steps = screen.getAllByTestId("trail-step");
    expect(steps).toHaveLength(4);
    expect(steps[3].getAttribute("data-missing")).toBe("true");
    expect(screen.getByTestId("trail-missing").textContent).toContain("not recorded");
    expect(screen.getByTestId("trail-ticket").textContent).toBe("GRPH-1");
  });

  it("a member who cannot edit sees the tag and the trail and no buttons", () => {
    render(<SpecCauseTag cause={cause()} />);
    fireEvent.click(screen.getByTestId("cause-tag"));
    expect(screen.queryByTestId("cause-confirm")).toBeNull();
    expect(screen.queryByTestId("cause-reject")).toBeNull();
    expect(screen.queryByTestId("cause-file")).toBeNull();
  });

  it("a person confirms, and can say that's not the cause", async () => {
    const a = actions();
    render(<SpecCauseTag cause={cause()} actions={a} />);
    fireEvent.click(screen.getByTestId("cause-tag"));
    expect(screen.queryByTestId("cause-file")).toBeNull();
    fireEvent.click(screen.getByTestId("cause-confirm"));
    await waitFor(() => expect(a.decide).toHaveBeenCalledWith({ kind: "part", key: "app:web" }, "confirmed"));
    fireEvent.click(screen.getByTestId("cause-reject"));
    await waitFor(() => expect(a.decide).toHaveBeenCalledWith({ kind: "part", key: "app:web" }, "rejected"));
  });

  it("offers filing a prompt issue only once confirmed, and never a PRD gap", () => {
    const decision = { decision: "confirmed" as const, by: "user:1", current: true, at: null, filed_item_id: null, reported_request_id: null };
    const { unmount } = render(<SpecCauseTag cause={cause({ decision })} actions={actions()} />);
    fireEvent.click(screen.getByTestId("cause-tag"));
    expect(screen.getByTestId("cause-file").textContent).toBe("File as a prompt issue");
    unmount();
    render(<SpecCauseTag cause={cause({ cause: "prd_gap_left_out", tag: "Possible PRD gap", decision })} actions={actions()} />);
    fireEvent.click(screen.getByTestId("cause-tag"));
    expect(screen.queryByTestId("cause-file")).toBeNull();
  });

  it("a report to Graphban is shown to be read and sent with the text on screen", async () => {
    const offer = { component: "grph", type: "feedback", title: "T", detail: "D" };
    const a = actions();
    (a.file as ReturnType<typeof vi.fn>).mockResolvedValue({ filed: false, report_offer: offer });
    const decision = { decision: "confirmed" as const, by: "user:1", current: true, at: null, filed_item_id: null, reported_request_id: null };
    render(<SpecCauseTag cause={cause({ decision })} actions={a} />);
    fireEvent.click(screen.getByTestId("cause-tag"));
    fireEvent.click(screen.getByTestId("cause-file"));
    await screen.findByTestId("cause-report");
    expect(a.report).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText("Report text"), { target: { value: "D edited" } });
    fireEvent.click(screen.getByTestId("cause-send-report"));
    await waitFor(() => expect(a.report).toHaveBeenCalledWith({ kind: "part", key: "app:web" }, "T", "D edited"));
    expect(await screen.findByTestId("cause-reported")).toBeTruthy();
  });
});

import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { SpecCause } from "@/lib/api";
import { gapHref, instructionsHref, prdHref, type CauseActions, SpecCauseTag } from "@/features/prds/SpecCause";
import { ticketHref } from "@/features/settings/ReleaseStoryPage";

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
  filePrd: vi.fn().mockResolvedValue({}),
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
    expect(screen.getByTestId("trail-ticket")).toHaveAttribute("href", "/triage?item=GRPH-1");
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

  const linked = (over: Partial<SpecCause> = {}): SpecCause => cause({
    trail: {
      status: "traced", range: { from: "a".repeat(40), to: "b".repeat(40) },
      tickets: [{ id: "GRPH-1", title: "add web" }],
      prd_section: { recorded: true, prd_id: "GRPH-P1", section: "The web", version: "1.0" },
      instructions: { recorded: true, delegation_id: "DEL-1", hash: "h", skills: { "graphban-work": "1" } },
      missing: [],
    },
    ...over,
  });

  it("links each trail step to its real address on self-host and when hosted", () => {
    expect(ticketHref("GRPH-1", false)).toBe("/triage?item=GRPH-1");
    expect(ticketHref("GRPH-1", true)).toBe("/p/GRPH/triage?item=GRPH-1");
    expect(prdHref("GRPH-P1", false, "The web")).toBe("/prds/GRPH-P1#the-web");
    expect(prdHref("GRPH-P1", true, "The web")).toBe("/p/GRPH/prds/GRPH-P1#the-web");
    expect(instructionsHref("GRPH-1", false)).toBe("/tracker?select=GRPH-1");
    expect(instructionsHref("GRPH-1", true)).toBe("/p/GRPH/tracker?select=GRPH-1");
    expect(gapHref({ kind: "part", key: "app:web" }, false, "GRPH-1")).toBe("/stack?component=app%3Aweb");
    expect(gapHref({ kind: "part", key: "app:web" }, true, "GRPH-1")).toBe("/p/GRPH/stack?component=app%3Aweb");
    expect(gapHref({ kind: "connection", key: "app:web > infra:db" }, false, "GRPH-1")).toBeNull();

    const { unmount } = render(<SpecCauseTag cause={linked()} hosted={false} />);
    fireEvent.click(screen.getByTestId("cause-tag"));
    expect(screen.getByTestId("trail-gap")).toHaveAttribute("href", "/stack?component=app%3Aweb");
    expect(screen.getByTestId("trail-ticket")).toHaveAttribute("href", "/triage?item=GRPH-1");
    expect(screen.getByTestId("trail-prd")).toHaveAttribute("href", "/prds/GRPH-P1#the-web");
    expect(screen.getByTestId("trail-instructions")).toHaveAttribute("href", "/tracker?select=GRPH-1");
    unmount();

    render(<SpecCauseTag cause={linked()} hosted={true} />);
    fireEvent.click(screen.getByTestId("cause-tag"));
    expect(screen.getByTestId("trail-gap")).toHaveAttribute("href", "/p/GRPH/stack?component=app%3Aweb");
    expect(screen.getByTestId("trail-ticket")).toHaveAttribute("href", "/p/GRPH/triage?item=GRPH-1");
    expect(screen.getByTestId("trail-prd")).toHaveAttribute("href", "/p/GRPH/prds/GRPH-P1#the-web");
    expect(screen.getByTestId("trail-instructions")).toHaveAttribute("href", "/p/GRPH/tracker?select=GRPH-1");
  });

  it("a connection gap with no address stays as text", () => {
    render(<SpecCauseTag cause={linked({ gap: { kind: "connection", key: "app:web > infra:db" } })} />);
    fireEvent.click(screen.getByTestId("cause-tag"));
    expect(screen.queryByTestId("trail-gap")).toBeNull();
    expect(screen.getByTestId("trail-gap-text").textContent).toBe("app:web > infra:db");
  });

  it("the ticket a cause was filed as is a link, self-hosted and hosted", () => {
    const decision = { decision: "confirmed" as const, by: "user:1", current: true, at: null, filed_item_id: "GRPH-9", reported_request_id: null };
    const { unmount } = render(<SpecCauseTag cause={cause({ decision })} hosted={false} />);
    expect(screen.getByTestId("cause-filed")).toHaveAttribute("href", "/triage?item=GRPH-9");
    unmount();
    render(<SpecCauseTag cause={cause({ decision })} hosted={true} />);
    expect(screen.getByTestId("cause-filed")).toHaveAttribute("href", "/p/GRPH/triage?item=GRPH-9");
  });

  it("after a reload a saved report shows Sent to Graphban and offers no second send", () => {
    const decision = { decision: "confirmed" as const, by: "user:1", current: true, at: null, filed_item_id: null, reported_request_id: "REQ-1" };
    render(<SpecCauseTag cause={cause({ decision, report_offer: { component: "grph", type: "feedback", title: "T", detail: "D" } })} actions={actions()} />);
    fireEvent.click(screen.getByTestId("cause-tag"));
    expect(screen.getByTestId("cause-reported").textContent).toContain("Sent to Graphban");
    expect(screen.queryByTestId("cause-send-report")).toBeNull();
    expect(screen.queryByTestId("cause-file")).toBeNull();
    expect(screen.queryByTestId("cause-report")).toBeNull();
  });

  it("File it here instead closes the report box", async () => {
    const offer = { component: "grph", type: "feedback", title: "T", detail: "D" };
    const a = actions();
    (a.file as ReturnType<typeof vi.fn>)
      .mockResolvedValueOnce({ filed: false, report_offer: offer })
      .mockResolvedValueOnce({ filed: true, item_id: "GRPH-9" });
    const decision = { decision: "confirmed" as const, by: "user:1", current: true, at: null, filed_item_id: null, reported_request_id: null };
    render(<SpecCauseTag cause={cause({ decision })} actions={a} />);
    fireEvent.click(screen.getByTestId("cause-tag"));
    fireEvent.click(screen.getByTestId("cause-file"));
    await screen.findByTestId("cause-report");
    fireEvent.click(screen.getByTestId("cause-file-here"));
    await waitFor(() => expect(a.file).toHaveBeenCalledWith({ kind: "part", key: "app:web" }, true));
    await waitFor(() => expect(screen.queryByTestId("cause-report")).toBeNull());
    expect(screen.queryByTestId("cause-send-report")).toBeNull();
  });
});

describe("GRPH-3735", () => {
  const prdGap = () => cause({ cause: "prd_gap_left_out", tag: "Possible PRD gap",
    decision: { decision: "confirmed", current: true, by: "user:1", at: null, filed_item_id: null, reported_request_id: null } });

  it("File as a PRD gap is offered for a confirmed PRD gap and files it", async () => {
    const a = { ...actions(), filePrd: vi.fn().mockResolvedValue({ filed: true }) };
    render(<SpecCauseTag cause={prdGap()} actions={a} />);
    fireEvent.click(screen.getByTestId("cause-tag"));
    expect(screen.queryByTestId("cause-file")).toBeNull();
    fireEvent.click(screen.getByTestId("cause-file-prd"));
    await waitFor(() => expect(a.filePrd).toHaveBeenCalledWith({ kind: "part", key: "app:web" }));
  });

  it("the open trail and its File as a PRD gap / That's not the cause buttons take the full row on a phone", () => {
    render(<SpecCauseTag cause={prdGap()} actions={actions()} />);
    fireEvent.click(screen.getByTestId("cause-tag"));
    const panel = screen.getByTestId("cause-panel");
    expect(panel.className).toMatch(/w-full/);
    expect(panel.className).toMatch(/basis-full/);
    expect(screen.getByTestId("cause-actions").className).toMatch(/max-sm:\[&>button\]:w-full/);
    expect(screen.getByTestId("cause-file-prd").textContent).toBe("File as a PRD gap");
    expect(screen.getByTestId("cause-reject").textContent).toBe("That's not the cause");
  });

  it("names the gap in the tag when a row has more than one cause", () => {
    render(<SpecCauseTag cause={cause()} named />);
    expect(screen.getByTestId("cause-tag").textContent).toBe("Possible prompt issue: app:web");
  });

  it("shows and links the PRD by the id people see, hosted and self-hosted", () => {
    const c = cause();
    c.trail.prd_section = { recorded: true, prd_id: "PRD-176", prd_key: "GRPH-P176", section: "The web", version: "1.0" };
    const { unmount } = render(<SpecCauseTag cause={c} hosted={false} />);
    fireEvent.click(screen.getByTestId("cause-tag"));
    expect(screen.getByTestId("trail-prd").textContent).toBe("GRPH-P176");
    expect(screen.getByTestId("trail-prd").getAttribute("href")).toBe("/prds/GRPH-P176#the-web");
    unmount();
    render(<SpecCauseTag cause={c} hosted />);
    fireEvent.click(screen.getByTestId("cause-tag"));
    expect(screen.getByTestId("trail-prd").textContent).toBe("GRPH-P176");
    expect(screen.getByTestId("trail-prd").getAttribute("href")).toBe("/p/GRPH/prds/GRPH-P176#the-web");
  });
});

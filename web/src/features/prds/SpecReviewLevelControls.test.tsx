import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ReviewLevelControls } from "@/features/prds/SpecSecurityReview";

const m = vi.hoisted(() => ({
  role: "owner",
  specReviewLevel: vi.fn(), setSpecReviewLevel: vi.fn(), rateSpecFinding: vi.fn(),
  acceptSpecVerdictRisk: vi.fn(), specSecurityReview: vi.fn(), specEnforceHolds: vi.fn(),
}));
vi.mock("@/lib/api", () => ({
  api: {
    specReviewLevel: (...a: unknown[]) => m.specReviewLevel(...a),
    specEnforceHolds: (...a: unknown[]) => m.specEnforceHolds(...a),
    setSpecReviewLevel: (...a: unknown[]) => m.setSpecReviewLevel(...a),
    rateSpecFinding: (...a: unknown[]) => m.rateSpecFinding(...a),
    acceptSpecVerdictRisk: (...a: unknown[]) => m.acceptSpecVerdictRisk(...a),
    specSecurityReview: (...a: unknown[]) => m.specSecurityReview(...a),
    me: async () => ({ id: "u1" }),
    members: async () => [{ user: { id: "u1" }, role: m.role }],
    projectMembers: async () => [{ user: { id: "u1" }, role: m.role }],
  },
}));

afterEach(() => { cleanup(); Object.values(m).forEach((f) => typeof f === "function" && "mockReset" in f && f.mockReset()); });

const level = { level: "advise", source: "person", set_by: "user:u1", set_at: null,
  ratings: { right: 3, wrong: 1, "not useful": 2, unrated: 0 } };
const review = { title: "Security review", status: "Reviewed", spec_version: "1", current_version: "1",
  findings: [{ id: "SF-1", severity: "high", summary: "delete is open", rating: null }],
  final_check: { named: { matches: [], differs: ["r1"], not_verified: [] } } };

function setup(role: string, canEdit: boolean, holds: string[] | "fail" | "pending" = ["auth: rule 'r1' differs"]) {
  m.role = role;
  m.specReviewLevel.mockResolvedValue(level);
  m.specSecurityReview.mockResolvedValue(review);
  if (holds === "fail") m.specEnforceHolds.mockRejectedValue(new Error("unavailable"));
  else if (holds === "pending") m.specEnforceHolds.mockReturnValue(new Promise(() => {}));
  else m.specEnforceHolds.mockResolvedValue({ holds });
  m.setSpecReviewLevel.mockResolvedValue({ ...level, level: "enforce" });
  m.rateSpecFinding.mockResolvedValue({});
  m.acceptSpecVerdictRisk.mockResolvedValue({});
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={qc}><ReviewLevelControls projectId="p" slug="auth" canEdit={canEdit} /></QueryClientProvider>);
}

describe("review level controls", () => {
  it("shows the level with right, wrong and not useful counts", async () => {
    setup("member", false);
    expect((await screen.findByTestId("review-level-now")).textContent).toMatch(/advise.*right 3, wrong 1, not useful 2/);
  });

  it("an owner changes the level", async () => {
    setup("owner", true);
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    fireEvent.click(await screen.findByTestId("level-enforce"));
    await waitFor(() => expect(confirm).toHaveBeenCalled());
    await waitFor(() => expect(m.setSpecReviewLevel).toHaveBeenCalledWith("p", "enforce"));
    confirm.mockRestore();
  });

  it("each level says what it does, and choosing enforce asks once naming what would be held now", async () => {
    setup("owner", true);
    const says = (await screen.findByTestId("level-says")).textContent ?? "";
    expect(says).toMatch(/off.*nothing is held/i);
    expect(says).toMatch(/advise.*Nothing is held/);
    expect(says).toMatch(/enforce.*missing or not independent, holds approval/);
    expect(says).toMatch(/holds a sign-off/);
    expect(says).not.toMatch(/holds approval and sign-off/);
    await waitFor(() => expect(m.specEnforceHolds).toHaveBeenCalled());
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    fireEvent.click(await screen.findByTestId("level-enforce"));
    await waitFor(() => expect(confirm).toHaveBeenCalledTimes(1));
    expect(String(confirm.mock.calls[0][0])).toMatch(/rule 'r1' differs/);
    expect(m.setSpecReviewLevel).not.toHaveBeenCalled();
    confirm.mockRestore();
  });

  it("choosing enforce names a missing required review at advise", async () => {
    setup("owner", true, ["auth: the required security review has not been made on this version (not reviewed — a review that failed or had no model is not a pass)"]);
    await waitFor(() => expect(m.specEnforceHolds).toHaveBeenCalled());
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    fireEvent.click(await screen.findByTestId("level-enforce"));
    await waitFor(() => expect(confirm).toHaveBeenCalled());
    expect(String(confirm.mock.calls[0][0])).toMatch(/auth:.*required security review has not been made/);
    expect(String(confirm.mock.calls[0][0])).not.toMatch(/would hold nothing/);
    confirm.mockRestore();
  });

  it("choosing enforce names a hold on another spec of the project", async () => {
    setup("owner", true, ["billing: open high finding SF-9: keys in the clear"]);
    await waitFor(() => expect(m.specEnforceHolds).toHaveBeenCalled());
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    fireEvent.click(await screen.findByTestId("level-enforce"));
    await waitFor(() => expect(confirm).toHaveBeenCalled());
    expect(String(confirm.mock.calls[0][0])).toMatch(/billing: open high finding/);
    confirm.mockRestore();
  });

  it("while the enforce holds are loading the question never says nothing would be held", async () => {
    setup("owner", true, "pending");
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    fireEvent.click(await screen.findByTestId("level-enforce"));
    expect(String(confirm.mock.calls[0][0])).toMatch(/could not be worked out/);
    expect(String(confirm.mock.calls[0][0])).not.toMatch(/would hold nothing/);
    confirm.mockRestore();
  });

  it("a failed read of what enforce would hold never says nothing would be held", async () => {
    setup("owner", true, "fail");
    await waitFor(() => expect(m.specEnforceHolds).toHaveBeenCalled());
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    fireEvent.click(await screen.findByTestId("level-enforce"));
    await waitFor(() => expect(confirm).toHaveBeenCalled());
    expect(String(confirm.mock.calls[0][0])).toMatch(/could not be worked out/);
    expect(String(confirm.mock.calls[0][0])).not.toMatch(/would hold nothing/);
    confirm.mockRestore();
  });

  it("choosing enforce names how many more holds there are past eight", async () => {
    const holds = Array.from({ length: 10 }, (_, i) => `spec-${i}: open high finding SF-${i}`);
    setup("owner", true, holds);
    await waitFor(() => expect(m.specEnforceHolds).toHaveBeenCalled());
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    fireEvent.click(await screen.findByTestId("level-enforce"));
    await waitFor(() => expect(confirm).toHaveBeenCalled());
    const asked = String(confirm.mock.calls[0][0]);
    expect(asked).toMatch(/spec-0: open high finding SF-0/);
    expect(asked).toMatch(/spec-7: open high finding SF-7/);
    expect(asked).not.toMatch(/spec-8:/);
    expect(asked).toMatch(/and 2 more/);
    confirm.mockRestore();
  });

  it("the accept form shows only when a rule differs and lists those rules", async () => {
    setup("owner", true);
    const rule = (await screen.findByLabelText("Rule")) as HTMLSelectElement;
    expect([...rule.options].map((o) => o.value)).toEqual(["", "r1"]);
    cleanup();
    m.specSecurityReview.mockResolvedValue({ ...review, final_check: { named: { matches: [], differs: [], not_verified: [] } } });
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<QueryClientProvider client={qc}><ReviewLevelControls projectId="p" slug="auth" canEdit /></QueryClientProvider>);
    await screen.findByTestId("level-says");
    expect(screen.queryByTestId("accept-risk")).toBeNull();
  });

  it("an editor marks a finding", async () => {
    setup("member", true);
    fireEvent.click(await screen.findByTestId("rate-SF-1-wrong"));
    await waitFor(() => expect(m.rateSpecFinding).toHaveBeenCalledWith("p", "auth", "SF-1", "wrong"));
  });

  it("an owner accepts the risk with a reason and an end date", async () => {
    setup("admin", true);
    await screen.findByTestId("accept-risk");
    fireEvent.change(screen.getByLabelText("Rule"), { target: { value: "r1" } });
    fireEvent.change(screen.getByLabelText("Reason"), { target: { value: "spec is wrong" } });
    fireEvent.change(screen.getByLabelText("End date"), { target: { value: "2027-02-01" } });
    fireEvent.click(screen.getByText("Accept the risk", { selector: "button" }));
    await waitFor(() => expect(m.acceptSpecVerdictRisk).toHaveBeenCalled());
    expect(m.acceptSpecVerdictRisk.mock.calls[0].slice(0, 4)).toEqual(["p", "auth", "r1", "spec is wrong"]);
  });

  it("a member who cannot use a control sees no button for it", async () => {
    setup("member", false);
    await screen.findByTestId("review-level-now");
    await waitFor(() => expect(m.specSecurityReview).toHaveBeenCalled());
    expect(screen.queryByTestId("level-enforce")).toBeNull();
    expect(screen.queryByTestId("accept-risk")).toBeNull();
    expect(screen.queryByTestId("rate-SF-1-wrong")).toBeNull();
  });
});

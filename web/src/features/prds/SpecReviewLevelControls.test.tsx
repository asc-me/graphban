import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ReviewLevelControls } from "@/features/prds/SpecSecurityReview";

const m = vi.hoisted(() => ({
  role: "owner",
  specReviewLevel: vi.fn(), setSpecReviewLevel: vi.fn(), rateSpecFinding: vi.fn(),
  acceptSpecVerdictRisk: vi.fn(), specSecurityReview: vi.fn(),
}));
vi.mock("@/lib/api", () => ({
  api: {
    specReviewLevel: (...a: unknown[]) => m.specReviewLevel(...a),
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

function setup(role: string, canEdit: boolean) {
  m.role = role;
  m.specReviewLevel.mockResolvedValue(level);
  m.specSecurityReview.mockResolvedValue(review);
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
    fireEvent.click(await screen.findByTestId("level-enforce"));
    await waitFor(() => expect(m.setSpecReviewLevel).toHaveBeenCalledWith("p", "enforce"));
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

import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { SpecSecurityReviewView } from "@/features/prds/SpecSecurityReview";

afterEach(cleanup);

const reviewed = {
  title: "Security review", status: "Reviewed" as const, spec_version: "1.0", current_version: "1.0",
  commit: "abc123", reviewer: "user:1", model: "opus", independent: true, reviewed_at: "2026-12-30T10:00:00Z",
  sound: ["cookies are HttpOnly"], not_checked: ["rate limiting"],
  not_true: [{ statement: "only an admin can delete", item_id: "GRPH-1" }],
  decisions: ["Is SSO in scope?"], changed_sections: [],
  findings: [{
    id: "SF-1", severity: "high" as const, summary: "delete is open", spec_part: "Rules",
    confirmation: "test" as const, recommendation: "check the role", state: "open" as const,
    item_id: "GRPH-2", fixed_by_item: null, accepted_by: null, accepted_reason: null, accepted_until: null,
  }],
  final_check: null,
};

describe("Security review section", () => {
  it("says Not reviewed for a spec with no review", () => {
    render(<SpecSecurityReviewView review={{ title: "Security review", status: "Not reviewed" }} />);
    expect(screen.getByTestId("security-review-status").textContent).toBe("Not reviewed");
  });

  it("names the sections changed since an older version was reviewed", () => {
    render(<SpecSecurityReviewView review={{ ...reviewed, current_version: "1.1", changed_sections: ["Sessions"] }} />);
    expect(screen.getByTestId("security-review-stale").textContent).toMatch(/Sections changed since: Sessions/);
  });

  it("shows what was reviewed, untrue statements, findings and decisions", () => {
    render(<SpecSecurityReviewView review={reviewed} />);
    expect(screen.getByTestId("security-review-reviewed").textContent).toMatch(/opus.*independent/);
    cleanup();
    render(<SpecSecurityReviewView review={{ ...reviewed, independent: false }} />);
    expect(screen.getByTestId("security-review-reviewed").textContent).toMatch(
      /not independent: at enforce a review that shares only the vendor and model still counts; one that shares an agent or access key does not/);
    expect(screen.getByTestId("security-not-true").textContent).toMatch(/only an admin can delete.*GRPH-1/);
    expect(screen.getByTestId("security-finding").textContent).toMatch(/high.*delete is open.*confirmed by test/);
    expect(screen.getByTestId("security-decisions").textContent).toMatch(/SSO/);
    expect(screen.queryByTestId("security-review-stale")).toBeNull();
  });

  it("shows the final check counts and each named rule", () => {
    render(<SpecSecurityReviewView review={{
      ...reviewed,
      final_check: {
        id: "SFC-1", prd_id: "GRPH-P1", slug: "auth-flow", spec_version: "1.0", commit: "abc",
        counts: { matches: 1, matches_by_reading: 0, differs: 1, not_verified: 1 },
        named: { matches: ["sessions expire"], differs: ["only an admin can delete"],
                 not_verified: ["keys rotate"] },
        verdicts: [],
      },
    }} />);
    const block = screen.getByTestId("security-final-check");
    expect(block).toHaveTextContent("1 match, 1 differ, 1 not verified");
    expect(block).toHaveTextContent("sessions expire");
    expect(block).toHaveTextContent("only an admin can delete");
    expect(block).toHaveTextContent("keys rotate");
  });
});

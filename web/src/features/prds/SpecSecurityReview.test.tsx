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
    expect(screen.getByTestId("security-not-true").textContent).toMatch(/only an admin can delete.*GRPH-1/);
    expect(screen.getByTestId("security-finding").textContent).toMatch(/high.*delete is open.*confirmed by test/);
    expect(screen.getByTestId("security-decisions").textContent).toMatch(/SSO/);
    expect(screen.queryByTestId("security-review-stale")).toBeNull();
  });
});

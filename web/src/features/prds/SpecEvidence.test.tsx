import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { SpecDesignEvidence, SpecDesignSummary } from "@/lib/api";
import { addDiagramLines, DesignSummary, SpecEvidence, SpecEvidenceView } from "@/features/prds/SpecEvidence";

const { specDesignEvidence, specReview, specReviewLevel, setSpecReviewLevel, specEnforceHolds,
  specSecurityReview, acceptSpecVerdictRisk } = vi.hoisted(() => ({
  specDesignEvidence: vi.fn(),
  specReview: vi.fn(),
  specReviewLevel: vi.fn(),
  setSpecReviewLevel: vi.fn(),
  specEnforceHolds: vi.fn(),
  specSecurityReview: vi.fn(),
  acceptSpecVerdictRisk: vi.fn(),
}));
vi.mock("@/lib/api", () => ({
  api: {
    specDesignEvidence: (...a: unknown[]) => specDesignEvidence(...a),
    specStackIds: async () => ({ ids: [] }),
    specReview: (...a: unknown[]) => specReview(...a),
    specReviewLevel: (...a: unknown[]) => specReviewLevel(...a),
    setSpecReviewLevel: (...a: unknown[]) => setSpecReviewLevel(...a),
    specEnforceHolds: (...a: unknown[]) => specEnforceHolds(...a),
    specSecurityReview: (...a: unknown[]) => specSecurityReview(...a),
    acceptSpecVerdictRisk: (...a: unknown[]) => acceptSpecVerdictRisk(...a),
    me: async () => ({ id: "u1" }),
    members: async () => [{ user: { id: "u1" }, role: "owner" }],
    putIdea: vi.fn(),
  },
}));
specReviewLevel.mockResolvedValue({ level: "off", source: "default", set_by: null, set_at: null,
  ratings: { right: 0, wrong: 0, "not useful": 0, unrated: 0 } });
specEnforceHolds.mockResolvedValue({ holds: [] });
specSecurityReview.mockResolvedValue({ title: "Security review", status: "Not reviewed" });

afterEach(() => {
  cleanup();
  specDesignEvidence.mockReset(); specReview.mockReset(); specReviewLevel.mockReset();
  setSpecReviewLevel.mockReset(); specEnforceHolds.mockReset(); specSecurityReview.mockReset();
  acceptSpecVerdictRisk.mockReset();
  specReviewLevel.mockResolvedValue({ level: "off", source: "default", set_by: null, set_at: null,
    ratings: { right: 0, wrong: 0, "not useful": 0, unrated: 0 } });
  specEnforceHolds.mockResolvedValue({ holds: [] });
  specSecurityReview.mockResolvedValue({ title: "Security review", status: "Not reviewed" });
});

const clear = (): SpecDesignEvidence => ({
  slug: "arch", spec_version: "1.0",
  approval: { slug: "arch", spec_version: "1.0", status: "verified", approver: "user:2", authors: ["user:1"], independent: true,
    commit: "abc1234", commit_state: "verified", commit_reason: "", unreadable_lines: 0 },
  currency: { status: "current", reviewed_at: "2026-12-03T00:00:00Z", added: [], removed: [] },
  match: { status: "measured", components: { matched: ["app:web"], recorded_not_drawn: [], drawn_not_recorded: [], unlinked: [], unresolved: [] },
    connections: { matched: [], recorded_not_drawn: [], drawn_not_recorded: [], unlinked: 0, protocol_differences: [] },
    exceptions: { off_map: [], undrawn: [] },
    counts: { components_matched: 1, components_recorded_not_drawn: 0, components_drawn_not_recorded: 0, components_unlinked: 0, components_unresolved: 0, connections_matched: 0, connections_recorded_not_drawn: 0, connections_drawn_not_recorded: 0, exceptions: 0 } },
  labels: { status: "measured", crossings: [], stores: [], counts: { crossings: 0, crossings_labelled: 0, crossings_unlabelled: 0, crossings_contradicted: 0, stores: 0, stores_labelled: 0 } },
  rules: { rules: [], counts: { rules: 0, passing: 0, failing: 0, stale: 0, unchecked: 0 } },
  security_review: { status: "reviewed", required: true, needed: false, matched: ["text: sign-in"], reason: "", set_by: null, set_at: null, source: "proposed",
    review: { title: "Security review", status: "Reviewed", spec_version: "1.0", current_version: "1.0", commit: "abc1234", reviewer: "user:2", model: "", independent: true, reviewed_at: "2026-12-03T00:00:00Z", sound: [], not_checked: [], not_true: [], decisions: [], changed_sections: [], findings: [], final_check: null } },
  project_head_sha: "headbbb",
  todo: [], todo_count: 0, blocking: false,
});
const withTodo = (ev: SpecDesignEvidence, ...t: [string, "agent" | "person"][]): SpecDesignEvidence => ({
  ...ev, todo: t.map(([key, who]) => ({ key, action: `Do ${key}`, why: `Because ${key}`, who, blocking: false })), todo_count: t.length,
});

describe("Evidence tab", () => {
  it("says nothing to do when every check is clear", () => {
    render(<SpecEvidenceView ev={clear()} canEdit />);
    expect(screen.getByTestId("evidence-headline").textContent).toBe("Nothing to do");
    expect(screen.queryByTestId("todo-list")).toBeNull();
  });

  it("lists things to do with who can do each one, and never blocking", () => {
    render(<SpecEvidenceView ev={withTodo(clear(), ["fix_labels", "agent"], ["independent_approval", "person"])} canEdit />);
    expect(screen.getByTestId("evidence-headline").textContent).toBe("2 things to do");
    expect(screen.getByTestId("evidence-blocking").textContent).toMatch(/None of this blocks/);
    const tags = screen.getAllByTestId("who-tag");
    expect(tags.map((e) => e.textContent)).toEqual(["Agent can do this", "Needs a person"]);
    expect(tags[0].className).not.toBe(tags[1].className);
    expect(tags[0].dataset.who).toBe("agent");
    expect(tags[1].dataset.who).toBe("person");
  });

  it("a member who cannot edit gets no buttons, only the words", () => {
    const ev = withTodo(clear(), ["fix_labels", "agent"], ["settle_match", "agent"]);
    render(<SpecEvidenceView ev={ev} canEdit={false} />);
    expect(screen.queryAllByTestId("todo-button")).toHaveLength(0);
    expect(screen.getAllByTestId("needs-editor")).toHaveLength(2);
  });

  it("a rule to-do has a button that goes to the rules section", () => {
    render(<SpecEvidenceView ev={withTodo(clear(), ["run_scan", "agent"])} canEdit />);
    expect(screen.getByTestId("todo-button").textContent).toMatch(/See the rule/);
  });

  it.each([
    ["by_author", /wrote it/],
    ["unknown", /Nobody is recorded/],
    ["commit_unverified", /commit couldn't be confirmed/],
    ["unreadable", /can't be read/],
  ] as const)("approval %s is named in words with an icon", (status, re) => {
    const ev = clear(); ev.approval = { ...ev.approval, status, approver: status === "unknown" ? null : "user:1", commit_reason: "not on the default branch", commit_state: "unverified" };
    render(<SpecEvidenceView ev={ev} canEdit />);
    expect(screen.getByTestId("approval-state").textContent).toMatch(re);
    expect(screen.getByTestId("done-when")).toBeTruthy();
    if (status === "unknown") expect(screen.getByText("Not recorded")).toBeTruthy();
    if (status === "commit_unverified") expect(screen.getByTestId("approval-commit").textContent).toMatch(/not on the default branch/);
  });

  it.each([["changed", /changed since/], ["overdue", /overdue/], ["not_comparable", /Can't tell/]] as const)("currency %s", (status, re) => {
    const ev = clear(); ev.currency = { ...ev.currency, status, added: status === "changed" ? ["Job queue"] : [], reason: "no map" };
    render(<SpecEvidenceView ev={ev} canEdit />);
    expect(screen.getByTestId("currency-state").textContent).toMatch(re);
    expect(screen.getByTestId("currency-state").dataset.tone).toBe(status === "not_comparable" ? "unknown" : "warn");
    if (status === "changed") expect(screen.getByTestId("currency-added").textContent).toMatch(/Job queue/);
  });

  it("still correct shows the commit first, then records it", async () => {
    const onReview = vi.fn().mockResolvedValue(undefined);
    const ev = clear(); ev.currency = { ...ev.currency, status: "changed", added: ["Job queue"] };
    render(<SpecEvidenceView ev={ev} canEdit onReview={onReview} defaultCommit="7c1e0b9" />);
    fireEvent.click(screen.getByTestId("still-correct-open"));
    expect(screen.getByTestId("review-commit-text").textContent).toBe("7c1e0b9");
    expect(screen.queryByTestId("review-commit")).toBeNull();
    expect(onReview).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("review-record"));
    await waitFor(() => expect(onReview).toHaveBeenCalledWith("7c1e0b9"));
  });

  it("still correct offers the project head, not the approved commit", async () => {
    const onReview = vi.fn().mockResolvedValue(undefined);
    const ev = clear();
    ev.approval = { ...ev.approval, commit: "approvedA" };
    ev.currency = { ...ev.currency, status: "changed", added: ["Job queue"] };
    ev.project_head_sha = "headB";
    render(<SpecEvidenceView ev={ev} canEdit onReview={onReview} defaultCommit={ev.project_head_sha} />);
    fireEvent.click(screen.getByTestId("still-correct-open"));
    expect(screen.getByTestId("review-commit-text").textContent).toBe("headB");
    expect(screen.getByTestId("review-panel").textContent).not.toContain("approvedA");
    fireEvent.click(screen.getByTestId("review-record"));
    await waitFor(() => expect(onReview).toHaveBeenCalledWith("headB"));
  });

  it("an unknown head leaves the commit empty and says so", () => {
    const ev = clear();
    ev.approval = { ...ev.approval, commit: "approvedA" };
    ev.currency = { ...ev.currency, status: "overdue" };
    ev.project_head_sha = "";
    render(<SpecEvidenceView ev={ev} canEdit onReview={vi.fn()} defaultCommit="" />);
    fireEvent.click(screen.getByTestId("still-correct-open"));
    expect(screen.getByTestId("review-commit-unknown").textContent).toMatch(/unknown/);
    expect((screen.getByTestId("review-commit") as HTMLInputElement).value).toBe("");
    expect(screen.getByTestId("review-panel").textContent).not.toContain("approvedA");
  });

  it("the Evidence tab offers the project head from the evidence read, not the approved commit", async () => {
    const ev = clear();
    ev.approval = { ...ev.approval, commit: "approvedA" };
    ev.currency = { ...ev.currency, status: "changed", added: ["Job queue"] };
    ev.project_head_sha = "headB";
    specDesignEvidence.mockResolvedValue(ev);
    specReview.mockResolvedValue({});
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <SpecEvidence projectId="p" slug="arch" title="Arch" body="" specVersion="1.0" canWrite />
      </QueryClientProvider>,
    );
    fireEvent.click(await screen.findByTestId("still-correct-open"));
    expect(screen.getByTestId("review-commit-text").textContent).toBe("headB");
    expect(screen.getByTestId("review-panel").textContent).not.toContain("approvedA");
    fireEvent.click(screen.getByTestId("review-record"));
    await waitFor(() => expect(specReview).toHaveBeenCalledWith("p", "arch", "headB"));
  });

  it("the Evidence tab leaves the commit empty when the head is unknown", async () => {
    const ev = clear();
    ev.approval = { ...ev.approval, commit: "approvedA" };
    ev.currency = { ...ev.currency, status: "overdue" };
    ev.project_head_sha = "";
    specDesignEvidence.mockResolvedValue(ev);
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <SpecEvidence projectId="p" slug="arch" title="Arch" body="" specVersion="1.0" canWrite />
      </QueryClientProvider>,
    );
    fireEvent.click(await screen.findByTestId("still-correct-open"));
    expect(screen.getByTestId("review-commit-unknown").textContent).toMatch(/unknown/);
    expect((screen.getByTestId("review-commit") as HTMLInputElement).value).toBe("");
    expect(screen.getByTestId("review-panel").textContent).not.toContain("approvedA");
  });

  it("a viewer cannot open still correct", () => {
    const ev = clear(); ev.currency = { ...ev.currency, status: "overdue" };
    render(<SpecEvidenceView ev={ev} canEdit={false} />);
    expect(screen.queryByTestId("still-correct-open")).toBeNull();
  });

  it("no map and a stale map are unknown, with what clears them", () => {
    for (const status of ["no_map", "map_stale"] as const) {
      const ev = clear(); ev.match = { status, reason: "r" };
      const { unmount } = render(<SpecEvidenceView ev={ev} canEdit />);
      expect(screen.getByTestId("match-state").dataset.tone).toBe("unknown");
      expect(screen.getAllByTestId("done-when").length).toBeGreaterThan(0);
      unmount();
    }
  });

  it("names differences in each direction and exceptions", () => {
    const ev = clear();
    ev.match = { ...ev.match, components: { matched: [], recorded_not_drawn: ["infra:queue"], drawn_not_recorded: ["arch:cache"], unlinked: ["arch:jobs"], unresolved: [] },
      connections: { matched: [], recorded_not_drawn: ["app:api > infra:queue"], drawn_not_recorded: ["app:cli > ext:github"], unlinked: 2, protocol_differences: [{ connection: "Fleet to API", drawn: "HTTPS", recorded: "HTTP" }] },
      exceptions: { off_map: [{ box: "arch:x", reason: "by hand" }], undrawn: [] },
      counts: { ...ev.match.counts!, components_recorded_not_drawn: 1, components_drawn_not_recorded: 1, components_unlinked: 1, connections_recorded_not_drawn: 1, connections_drawn_not_recorded: 1, exceptions: 1 } };
    render(<SpecEvidenceView ev={ev} canEdit />);
    const text = screen.getByTestId("check-match").textContent!;
    for (const w of ["infra:queue", "arch:cache", "arch:jobs", "app:api > infra:queue", "app:cli > ext:github", "drawn HTTPS, recorded HTTP", "arch:x: by hand", "2 connections can't be compared"]) {
      expect(text).toContain(w);
    }
    expect(screen.getByTestId("match-state").textContent).toMatch(/7 differences/);
  });

  it("an exception saves a correction and leaves the live version unchanged", async () => {
    const onSave = vi.fn().mockResolvedValue("correction v1.1");
    const ev = clear();
    ev.match = { ...ev.match, components: { ...ev.match.components!, unlinked: ["arch:jobs"] },
      counts: { ...ev.match.counts!, components_unlinked: 1 } };
    render(<SpecEvidenceView ev={ev} canEdit onSave={onSave} stackIds={[{ id: "app:web", label: "Web" }]} />);
    fireEvent.click(screen.getByTestId("excuse-part"));
    fireEvent.change(screen.getByLabelText("Reason"), { target: { value: "run by hand" } });
    fireEvent.click(screen.getByTestId("part-confirm"));
    expect(screen.getByTestId("pending-bar").textContent).toMatch(/live version 1\.0 stays as it is/);
    fireEvent.click(screen.getByTestId("see-lines"));
    expect(screen.getByTestId("pending-lines").textContent).toBe('%% off-map jobs: "run by hand"');
    expect(onSave).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("save-correction"));
    await waitFor(() => expect(screen.getByTestId("saved-bar").textContent).toMatch(/correction v1\.1.*still describe the live version 1\.0/));
    expect(onSave).toHaveBeenCalledTimes(1);
  });

  it("linking a part adds a stack line", () => {
    const ev = clear();
    ev.match = { ...ev.match, components: { ...ev.match.components!, unlinked: ["arch:jobs"] }, counts: { ...ev.match.counts!, components_unlinked: 1 } };
    render(<SpecEvidenceView ev={ev} canEdit onSave={vi.fn()} stackIds={[{ id: "app:web", label: "Web" }]} />);
    fireEvent.click(screen.getByTestId("link-part"));
    fireEvent.change(screen.getByLabelText("Stack part"), { target: { value: "app:web" } });
    fireEvent.click(screen.getByTestId("part-confirm"));
    fireEvent.click(screen.getByTestId("see-lines"));
    expect(screen.getByTestId("pending-lines").textContent).toBe("%% stack jobs: app:web");
  });

  it("a box from another spec has no Link buttons and names that spec", () => {
    const ev = clear();
    ev.match = { ...ev.match, components: { ...ev.match.components!, unlinked: ["other:jobs"] },
      counts: { ...ev.match.counts!, components_unlinked: 1 } };
    render(<SpecEvidenceView ev={ev} canEdit onSave={vi.fn()} stackIds={[{ id: "app:web", label: "Web" }]} />);
    expect(screen.getByTestId("check-match").textContent).toContain("other:jobs");
    expect(screen.getByTestId("other-spec").textContent).toBe("in spec other");
    expect(screen.queryByTestId("link-part")).toBeNull();
    expect(screen.queryByTestId("excuse-part")).toBeNull();
    expect(screen.queryByTestId("pending-bar")).toBeNull();
  });

  it("a same-named box on this spec still links, and the other spec's box does not", () => {
    const ev = clear();
    ev.match = { ...ev.match, components: { ...ev.match.components!, unlinked: ["arch:jobs", "other:jobs"] },
      counts: { ...ev.match.counts!, components_unlinked: 2 } };
    render(<SpecEvidenceView ev={ev} canEdit onSave={vi.fn()} stackIds={[{ id: "app:web", label: "Web" }]} />);
    expect(screen.getAllByTestId("link-part")).toHaveLength(1);
    expect(screen.getAllByTestId("excuse-part")).toHaveLength(1);
    expect(screen.getByTestId("other-spec").textContent).toBe("in spec other");
    fireEvent.click(screen.getByTestId("link-part"));
    fireEvent.change(screen.getByLabelText("Stack part"), { target: { value: "app:web" } });
    fireEvent.click(screen.getByTestId("part-confirm"));
    fireEvent.click(screen.getByTestId("see-lines"));
    expect(screen.getByTestId("pending-lines").textContent).toBe("%% stack jobs: app:web");
  });

  it("a contradicted label and missing labels are named; an unreadable line is not counted", () => {
    const ev = clear();
    ev.labels = { status: "measured", crossings: [{ connection: "arch:a > b", labelled: true, contradicted: true, transit: "tls" }, { connection: "arch:b > c", labelled: false, contradicted: false, transit: null }],
      stores: [{ box: "arch:cache", classes: [], labelled: false }],
      counts: { crossings: 2, crossings_labelled: 1, crossings_unlabelled: 1, crossings_contradicted: 1, stores: 1, stores_labelled: 0 } };
    const { unmount } = render(<SpecEvidenceView ev={ev} canEdit />);
    expect(screen.getByTestId("labels-state").textContent).toMatch(/1 label disagrees with the system, 2 missing/);
    expect(screen.getByTestId("check-labels").textContent).toContain("arch:cache");
    expect(screen.getByTestId("check-labels").textContent).toMatch(/Done when/);
    unmount();
    const miss = clear();
    miss.labels = { status: "measured",
      crossings: [
        { connection: "arch:a > b", labelled: false, contradicted: false, auth: null, transit: "tls" },
        { connection: "arch:b > c", labelled: false, contradicted: false, auth: "session", transit: null },
        { connection: "arch:c > d", labelled: false, contradicted: false, auth: null, transit: null },
      ],
      stores: [], counts: { crossings: 3, crossings_labelled: 0, crossings_unlabelled: 3, crossings_contradicted: 0, stores: 0, stores_labelled: 0 } };
    const second = render(<SpecEvidenceView ev={miss} canEdit />);
    const labels = screen.getByTestId("check-labels").textContent!;
    expect(labels).toContain("no sign-in label");
    expect(labels).toContain("no encryption label");
    expect(labels).toContain("no sign-in or encryption label");
    second.unmount();
    const bad = clear(); bad.labels = { ...bad.labels, status: "incomplete" };
    render(<SpecEvidenceView ev={bad} canEdit />);
    expect(screen.getByTestId("labels-state").dataset.tone).toBe("unknown");
    expect(screen.getByTestId("check-labels").textContent).toMatch(/Done when/);
  });

  it("a failing rule, an unchecked rule and the level tags are shown; the level follows the rule", () => {
    const mk = (level: "enforce" | "observe" | "report") => {
      const ev = clear();
      ev.rules = { rules: [
        { spec: "arch", rule: "Review once", check: "rule r", level, status: level === "enforce" ? "passing" : "failing", reason: level === "observe" ? "at observe, not enforced" : "" },
        { spec: "arch", rule: "Backups", check: null, level: "report", status: "unchecked", reason: "no check" },
        { spec: "arch", rule: "Secrets", check: "scan secrets", level: "report", status: "stale", reason: "scan is behind" },
      ], counts: { rules: 3, passing: level === "enforce" ? 1 : 0, failing: level === "enforce" ? 0 : 1, stale: 1, unchecked: 1 } };
      return ev;
    };
    const { unmount } = render(<SpecEvidenceView ev={mk("observe")} canEdit />);
    const rows = () => screen.getAllByTestId("rule-row");
    expect(rows()[0].textContent).toMatch(/Failing.*at observe, not enforced.*Observing/);
    expect(rows()[1].textContent).toMatch(/No check/);
    expect(rows()[2].textContent).toMatch(/Out of date/);
    unmount();
    render(<SpecEvidenceView ev={mk("enforce")} canEdit />);
    expect(rows()[0].textContent).toMatch(/Passing.*Enforced/);
    // The five checks themselves always report only. Rules show each rule's own level.
    for (const id of ["approval", "current", "match", "labels"]) {
      expect(screen.getByTestId(`check-${id}`).querySelector("[data-level]")!.getAttribute("data-level")).toBe("report");
    }
    expect(screen.getByTestId("check-rules").querySelector("h3")!.parentElement!.querySelector("[data-level]")).toBeNull();
    expect(screen.getByTestId("rules-note").textContent).toBe("Each rule shows its own level");
    expect(screen.getByTestId("check-rules").textContent).toMatch(/Done when/);
  });

  it("a failing check that is not a rule check clears when the check passes, not by being set to enforce", () => {
    const ev = clear();
    ev.rules = { rules: [
      { spec: "arch", rule: "Secrets", check: "scan secrets", level: "report", status: "failing", reason: "the scan has findings" },
    ], counts: { rules: 1, passing: 0, failing: 1, stale: 0, unchecked: 0 } };
    render(<SpecEvidenceView ev={ev} canEdit />);
    const text = screen.getByTestId("check-rules").textContent!;
    expect(text).toMatch(/passes/);
    expect(text).not.toContain("set to enforce");
    expect(text).not.toContain("up to date");
    expect(text).not.toContain("has a check");
  });

  it("a failing rule check says it clears when the rule is set to enforce", () => {
    const ev = clear();
    ev.rules = { rules: [
      { spec: "arch", rule: "Review once", check: "rule r", level: "observe", status: "failing", reason: "at observe, not enforced" },
    ], counts: { rules: 1, passing: 0, failing: 1, stale: 0, unchecked: 0 } };
    render(<SpecEvidenceView ev={ev} canEdit />);
    const text = screen.getByTestId("check-rules").textContent!;
    expect(text).toContain("set to enforce");
    expect(text).not.toMatch(/passes/);
  });

  it("names only the kinds of open check that are present", () => {
    const single = (rule: { check: string | null; status: "failing" | "stale" | "unchecked" }, present: RegExp, absent: RegExp[]) => {
      const ev = clear();
      ev.rules = { rules: [
        { spec: "arch", rule: "One", check: rule.check, level: "report", status: rule.status, reason: "" },
      ], counts: { rules: 1, passing: 0, failing: rule.status === "failing" ? 1 : 0, stale: rule.status === "stale" ? 1 : 0, unchecked: rule.status === "unchecked" ? 1 : 0 } };
      const { unmount } = render(<SpecEvidenceView ev={ev} canEdit />);
      const text = screen.getByTestId("check-rules").textContent!;
      expect(text).toMatch(present);
      for (const re of absent) expect(text).not.toMatch(re);
      unmount();
    };
    single({ check: "scan secrets", status: "failing" }, /passes/, [/set to enforce/, /up to date/, /has a check/]);
    single({ check: "rule r", status: "failing" }, /set to enforce/, [/passes/, /up to date/, /has a check/]);
    single({ check: "scan secrets", status: "stale" }, /up to date/, [/set to enforce/, /passes/, /has a check/]);
    single({ check: null, status: "unchecked" }, /has a check, or is left as a statement/, [/set to enforce/, /passes/, /up to date/]);

    const ev = clear();
    ev.rules = { rules: [
      { spec: "arch", rule: "Secrets", check: "scan secrets", level: "report", status: "failing", reason: "" },
      { spec: "arch", rule: "Backups", check: null, level: "report", status: "unchecked", reason: "" },
    ], counts: { rules: 2, passing: 0, failing: 1, stale: 0, unchecked: 1 } };
    render(<SpecEvidenceView ev={ev} canEdit />);
    const text = screen.getByTestId("check-rules").textContent!;
    expect(text).toMatch(/passes/);
    expect(text).toContain("has a check, or is left as a statement");
    expect(text).not.toContain("set to enforce");
    expect(text).not.toContain("up to date");
  });

  it("the enforced key names this spec's rules, and says No rules when there are none", () => {
    const empty = render(<SpecEvidenceView ev={clear()} canEdit />);
    expect(screen.getByTestId("key-enforce").textContent).toBe("No rules");
    expect(screen.getByTestId("key-observe").textContent).toBe("No rules");
    empty.unmount();
    const ev = clear();
    ev.rules = { rules: [
      { spec: "arch", rule: "Reviewers from two vendors", check: "rule vendors", level: "enforce", status: "passing", reason: "" },
      { spec: "arch", rule: "A review must break the code once", check: "rule once", level: "observe", status: "failing", reason: "at observe, not enforced" },
    ], counts: { rules: 2, passing: 1, failing: 1, stale: 0, unchecked: 0 } };
    render(<SpecEvidenceView ev={ev} canEdit />);
    expect(screen.getByTestId("key-enforce").textContent).toContain("Reviewers from two vendors");
    expect(screen.getByTestId("key-observe").textContent).toContain("A review must break the code once");
    const tags = screen.getAllByTestId("level-tag");
    const enforce = tags.find((t) => t.getAttribute("data-level") === "enforce")!;
    const observe = tags.find((t) => t.getAttribute("data-level") === "observe")!;
    const report = tags.find((t) => t.getAttribute("data-level") === "report")!;
    expect(enforce.className).not.toBe(observe.className);
    expect(observe.className).not.toBe(report.className);
    expect(enforce.className).toMatch(/bg-fg/);
    expect(observe.className).toMatch(/border-solid/);
    expect(report.className).toMatch(/border-dashed/);
  });

  it.each([
    ["needed", "Needed, and not done yet"],
    ["reviewed", "Reviewed"],
    ["turned_off", "Turned off"],
  ] as const)("security review %s is named, with what it matched", (status, say) => {
    const ev = clear();
    ev.security_review = {
      ...ev.security_review!, status, needed: status === "needed",
      matched: ["text: sign-in"],
      reason: status === "turned_off" ? "Describes a test page with no real data." : "",
      set_by: status === "turned_off" ? "user:owner" : null,
      set_at: status === "turned_off" ? "2026-12-30T00:00:00Z" : null,
      source: status === "turned_off" ? "person" : "proposed",
      review: status === "reviewed" ? ev.security_review!.review : { title: "Security review", status: "Not reviewed" },
    };
    if (status === "needed") ev.todo = [{ key: "security_review", action: "Get the security review done", why: "Needed because text: sign-in.", who: "agent", blocking: false }], ev.todo_count = 1;
    render(<SpecEvidenceView ev={ev} canEdit />);
    expect(screen.getByTestId("security-review-state").textContent).toMatch(new RegExp(say));
    expect(screen.getByTestId("security-review-why").textContent).toMatch(/sign-in/);
    expect(screen.getByTestId("check-review").querySelector("[data-level]")!.getAttribute("data-level")).toBe("report");
    if (status === "needed") {
      expect(screen.getByTestId("done-when")).toBeTruthy();
      expect(screen.getByTestId("todo-row").textContent).toMatch(/Agent can do this/);
    }
    if (status === "turned_off") expect(screen.getByTestId("security-review-why").textContent).toMatch(/user:owner.*Describes a test page/);
  });

  it("a review that is not independent leaves the review needed and says so", () => {
    const ev = clear();
    ev.security_review = { ...ev.security_review!, status: "needed", needed: true, not_independent: true };
    ev.todo = [{ key: "security_review", action: "Get the security review done", why: "Needed because text: sign-in. The review of this version is not independent, so it does not count: another agent reviews it.", who: "agent", blocking: false }];
    ev.todo_count = 1;
    render(<SpecEvidenceView ev={ev} canEdit />);
    expect(screen.getByTestId("security-review-state").textContent).toMatch(/Needed: the review of this version is not independent/);
    expect(screen.getByTestId("security-review-state").textContent).not.toMatch(/not done yet/);
    expect(screen.getByTestId("check-review").textContent).toMatch(/Done when:.*independent reviewer/);
    const row = screen.getByTestId("todo-row");
    expect(row.textContent).toMatch(/Get the security review done/);
    expect(row.textContent).toMatch(/not independent, so it does not count/);
  });

  it("an unreadable match says what clears it", () => {
    const ev = clear(); ev.match = { status: "incomplete", reason: "a line can't be read" };
    render(<SpecEvidenceView ev={ev} canEdit />);
    expect(screen.getByTestId("check-match").textContent).toMatch(/Done when:.*unreadable line/);
  });
});

describe("addDiagramLines", () => {
  const body = "## D\n```mermaid\n%% type: architecture\nflowchart LR\na[A]\n%% stack a: web/\n```\ntext";
  it("adds lines inside the architecture fence and replaces the box's old line", () => {
    const out = addDiagramLines(body, ["%% stack a: app:x"], "arch:a");
    expect(out).toContain("a[A]\n%% stack a: app:x\n```");
    expect(out).not.toContain("web/");
    expect(out.endsWith("text")).toBe(true);
  });

  it("writes into the fence that contains the box, not the first architecture fence", () => {
    const two = [
      "## D",
      "```mermaid",
      "%% type: architecture",
      "flowchart LR",
      "web[Web]",
      "%% stack web: app:web",
      "```",
      "```mermaid",
      "%% type: architecture",
      "flowchart LR",
      "jobs[Jobs]",
      "```",
      "tail",
    ].join("\n");
    const out = addDiagramLines(two, ["%% stack jobs: app:web"], "arch:jobs", "arch");
    const fences = [...out.matchAll(/```mermaid\n([\s\S]*?)```/g)].map((m) => m[1]);
    expect(fences).toHaveLength(2);
    expect(fences[0]).toContain("%% stack web: app:web");
    expect(fences[0]).not.toContain("%% stack jobs:");
    expect(fences[1]).toContain("jobs[Jobs]");
    expect(fences[1]).toContain("%% stack jobs: app:web");
    expect(out.endsWith("tail")).toBe(true);
  });

  it("does not write another spec's box, even when this spec has a box of the same name", () => {
    const same = "## D\n```mermaid\n%% type: architecture\nflowchart LR\njobs[Jobs]\n%% stack jobs: app:old\n```\n";
    const out = addDiagramLines(same, ["%% stack jobs: app:web"], "other:jobs", "arch");
    expect(out).toBe(same);
    expect(out).toContain("%% stack jobs: app:old");
    expect(out).not.toContain("app:web");
  });
});

describe("Design evidence summary", () => {
  it("shows the counts sent, and Unknown when a result was not measured", () => {
    const data: SpecDesignSummary = { sent: {
      approval: { status: "measured", counts: { specs: 2, verified: 1, by_author: 1 } },
      currency: { status: "measured", counts: { current: 2 } },
      match: { status: "no_map" }, labels: { status: "measured", labelled: 3, crossings: 5 },
      rules: { status: "measured", counts: { passing: 3, failing: 1 } } }, specs: [] };
    render(<DesignSummary query={{ data, isError: false } as never} />);
    expect(screen.getByTestId("summary-approval").textContent).toMatch(/1 verified · 1 by its own author/);
    expect(screen.getByTestId("summary-match").textContent).toMatch(/Unknown: no map/);
    expect(screen.getByTestId("summary-labels").textContent).toMatch(/3 crossings labelled/);
    expect(screen.getByTestId("summary-rules").textContent).toMatch(/3 passing · 1 failing/);
  });

  it("a failed load says so and shows no zeros", () => {
    render(<DesignSummary query={{ data: undefined, isError: true } as never} />);
    expect(screen.getByTestId("design-summary-failed")).toBeTruthy();
    expect(screen.queryByTestId("design-summary")).toBeNull();
  });
});

describe("Cause tags (GRPH-3736)", () => {
  const cause = {
    gap: { kind: "part" as const, key: "app:web" }, need: "spec" as const, cause: "prd_gap_left_out",
    tag: "Possible PRD gap" as const, possible: true as const, confirmed: false, trail_hash: "h",
    decision: null, report_offer: null,
    trail: { status: "traced", range: null, tickets: [{ id: "GRPH-1", title: "t" }], prd_section: null, instructions: null, missing: [] },
  };

  it("a tag sits beside who can do it, wrapping on one row; a member who cannot edit gets no buttons", () => {
    const ev = { ...withTodo(clear(), ["settle_match", "agent"]), causes: [cause] };
    render(<SpecEvidenceView ev={ev} canEdit={false} />);
    const row = screen.getByTestId("todo-row");
    const tags = screen.getByTestId("todo-tags");
    expect(tags.className).toMatch(/flex-wrap/);
    expect(tags.querySelector("[data-testid=who-tag]")).toBeTruthy();
    expect(tags.querySelector("[data-testid=cause-tag]")?.textContent).toBe("Possible PRD gap");
    expect(row.querySelector("[data-testid=cause-tag]")?.textContent).toBe("Possible PRD gap");
    fireEvent.click(screen.getByTestId("cause-tag"));
    expect(screen.queryByTestId("cause-confirm")).toBeNull();
    const panel = screen.getByTestId("cause-panel");
    expect(tags.contains(panel)).toBe(true);
    expect(panel.className).toMatch(/basis-full/);
  });

  it("on a phone the todo row and its open trail take the full row width (GRPH-3735)", () => {
    const confirmed = {
      ...cause,
      decision: { decision: "confirmed" as const, by: "user:1", current: true, at: null, filed_item_id: null, reported_request_id: null },
    };
    const ev = { ...withTodo(clear(), ["settle_match", "agent"]), causes: [confirmed] };
    const actions = {
      decide: vi.fn(), file: vi.fn(), report: vi.fn(), filePrd: vi.fn(),
    };
    render(<SpecEvidenceView ev={ev} canEdit causeActions={actions} />);
    const row = screen.getByTestId("todo-row");
    expect(row.querySelector(".max-sm\\:hidden")).toBeTruthy();
    expect(row.querySelector(".max-sm\\:basis-full")).toBeTruthy();
    fireEvent.click(screen.getByTestId("cause-tag"));
    const panel = screen.getByTestId("cause-panel");
    expect(panel.className).toMatch(/w-full/);
    expect(panel.className).toMatch(/basis-full/);
    const buttons = screen.getByTestId("cause-actions");
    expect(buttons.className).toMatch(/max-sm:\[&>button\]:w-full/);
    expect(screen.getByTestId("cause-file-prd").textContent).toBe("File as a PRD gap");
    expect(screen.getByTestId("cause-reject").textContent).toBe("That's not the cause");
  });

  it("the Specs page lists undecided causes and counts trails with a missing step", async () => {
    const { UndecidedCauses } = await import("@/features/prds/SpecEvidence");
    const query = { isError: false, data: { counts: { trails: 3, with_missing_step: 1, undecided: 1, rejected: 0 },
      undecided: [{ gap: { kind: "part", key: "app:web" }, tag: "Possible PRD gap", label: "x", tickets: [{ id: "GRPH-1", title: "t" }] }] } };
    render(<UndecidedCauses query={query as never} />);
    expect(screen.getByTestId("causes-missing").textContent).toContain("1 of 3");
    expect(screen.getAllByTestId("undecided-cause")).toHaveLength(1);
  });
});

// GRPH-3795: the page says what the server holds, from `holds` and the blocking rows.
describe("Evidence tab at each security review level", () => {
  const held = (): SpecDesignEvidence => ({
    ...clear(), review_level: "enforce", blocking: true,
    holds: { approval: ["open high finding SF-1: delete is open"], signoff: ["arch: rule 'r1' differs"] },
    levels: { security_review: "enforce" },
    todo: [
      { key: "approval_held", action: "Approving this spec is held", why: "open high finding SF-1", who: "person", blocking: true },
      { key: "signoff_held", action: "Signing off work is held", why: "rule r1 differs", who: "person", blocking: true },
      { key: "fix_labels", action: "Fix labels", why: "x", who: "agent", blocking: false },
    ], todo_count: 3,
  });

  it("at enforce, blocking rows come first with the Blocking tag, and the line says what is held", () => {
    render(<SpecEvidenceView ev={held()} canEdit />);
    const rows = screen.getAllByTestId("todo-row");
    expect(rows.map((r) => r.dataset.key)).toEqual(["approval_held", "signoff_held", "fix_labels"]);
    expect(rows[0].textContent).toMatch(/Blocking/);
    expect(rows[1].textContent).toMatch(/Blocking/);
    expect(rows[2].textContent).not.toMatch(/Blocking/);
    const line = screen.getByTestId("evidence-blocking").textContent;
    expect(line).toMatch(/approving this spec and signing off work are held/);
    expect(line).not.toMatch(/None of this blocks/);
  });

  it("at advise and off the line reads as it did", () => {
    for (const level of ["advise", "off"] as const) {
      render(<SpecEvidenceView ev={{ ...withTodo(clear(), ["fix_labels", "agent"]), review_level: level }} canEdit />);
      expect(screen.getByTestId("evidence-blocking").textContent).toMatch(/None of this blocks/);
      expect(screen.queryByText("Blocking")).toBeNull();
      cleanup();
    }
  });

  it("at enforce the security review shows Enforced, not Reports only", () => {
    render(<SpecEvidenceView ev={held()} canEdit />);
    const tag = screen.getByTestId("check-review").querySelector("[data-testid=level-tag]") as HTMLElement;
    expect(tag.dataset.level).toBe("enforce");
    expect(tag.textContent).toBe("Enforced");
    expect(screen.getByTestId("key-enforce").textContent).toMatch(/Security review/);
    expect(screen.getByTestId("key-enforce").textContent).not.toMatch(/No rules/);
    expect(screen.getByTestId("key-enforce").textContent).toMatch(/missing or not independent, holds approval/);
    expect(screen.getByTestId("key-enforce").textContent).toMatch(/holds a sign-off/);
  });

  it("at enforce a missing review is one Blocking row with the button and Agent can do this", () => {
    render(<SpecEvidenceView ev={{
      ...held(),
      holds: { approval: ["the required security review has not been made on this version (not reviewed — a review that failed or had no model is not a pass)"], signoff: [] },
      todo: [
        { key: "security_review", action: "Get the security review done", why: "the required security review has not been made on this version (not reviewed — a review that failed or had no model is not a pass)", who: "agent", blocking: true },
        { key: "fix_labels", action: "Fix labels", why: "x", who: "agent", blocking: false },
      ],
      todo_count: 2,
    }} canEdit />);
    const rows = screen.getAllByTestId("todo-row");
    expect(rows.map((r) => r.dataset.key)).toEqual(["security_review", "fix_labels"]);
    expect(rows[0].textContent).toMatch(/Blocking/);
    expect(rows[0].textContent).toMatch(/Agent can do this/);
    expect(rows[0].querySelector("[data-testid=todo-button]")).toBeTruthy();
    expect(screen.queryByText("Approving this spec is held")).toBeNull();
  });
});

describe("Evidence tab refreshes after a level or risk change", () => {
  const level = { level: "advise", source: "person", set_by: "user:u1", set_at: null,
    ratings: { right: 0, wrong: 0, "not useful": 0, unrated: 0 } };
  const review = { title: "Security review", status: "Reviewed", spec_version: "1.0", current_version: "1.0",
    findings: [], final_check: { named: { matches: [], differs: ["r1"], not_verified: [] } } };
  const stale = { queries: { retry: false, refetchOnWindowFocus: false, staleTime: 15_000 } };

  const adviseEv = (): SpecDesignEvidence => ({
    ...clear(), review_level: "advise", blocking: false, differing_rules: ["r1"],
    holds: { approval: [], signoff: [] },
    todo: [{ key: "fix_labels", action: "Fix labels", why: "x", who: "agent", blocking: false }],
    todo_count: 1,
  });
  const enforceEv = (): SpecDesignEvidence => ({
    ...clear(), review_level: "enforce", blocking: true, differing_rules: ["r1"],
    holds: { approval: ["the required security review has not been made on this version (not reviewed — a review that failed or had no model is not a pass)"], signoff: ["arch: rule 'r1' differs"] },
    levels: { security_review: "enforce" },
    todo: [
      { key: "security_review", action: "Get the security review done", why: "the required security review has not been made on this version", who: "agent", blocking: true },
      { key: "signoff_held", action: "Signing off work is held", why: "rule r1 differs", who: "person", blocking: true },
    ],
    todo_count: 2,
  });

  it("after choosing enforce the evidence is read again and the page shows the Blocking line", async () => {
    let current: "advise" | "enforce" = "advise";
    specDesignEvidence.mockImplementation(async () => current === "enforce" ? enforceEv() : adviseEv());
    specReviewLevel.mockImplementation(async () => ({ ...level, level: current }));
    specSecurityReview.mockResolvedValue(review);
    specEnforceHolds.mockResolvedValue({ holds: ["arch: the required security review has not been made on this version"] });
    setSpecReviewLevel.mockImplementation(async (_p: string, next: "advise" | "enforce") => {
      current = next;
      return { ...level, level: next };
    });
    const qc = new QueryClient({ defaultOptions: stale });
    render(
      <QueryClientProvider client={qc}>
        <SpecEvidence projectId="p" slug="arch" title="Arch" body="" specVersion="1.0" canWrite />
      </QueryClientProvider>,
    );
    expect((await screen.findByTestId("evidence-blocking")).textContent).toMatch(/None of this blocks/);
    const readsBefore = specDesignEvidence.mock.calls.length;
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    fireEvent.click(await screen.findByTestId("level-enforce"));
    await waitFor(() => expect(setSpecReviewLevel).toHaveBeenCalledWith("p", "enforce"));
    await waitFor(() => expect(specDesignEvidence.mock.calls.length).toBeGreaterThan(readsBefore));
    await waitFor(() => expect(screen.getByTestId("evidence-blocking").textContent).toMatch(/Blocking are cleared/));
    expect(screen.getByTestId("evidence-blocking").textContent).not.toMatch(/None of this blocks/);
    expect(screen.getAllByTestId("todo-row")[0].textContent).toMatch(/Blocking/);
    confirm.mockRestore();
  });

  it("after accepting a risk the rule is gone from the form and from the question", async () => {
    let differs = ["r1"];
    specDesignEvidence.mockImplementation(async () => ({ ...adviseEv(), differing_rules: differs }));
    specReviewLevel.mockResolvedValue(level);
    specSecurityReview.mockImplementation(async () => ({ ...review, final_check: { named: { matches: [], differs, not_verified: [] } } }));
    specEnforceHolds.mockImplementation(async () => ({
      holds: differs.length ? ["arch: rule 'r1' differs"] : [],
    }));
    acceptSpecVerdictRisk.mockImplementation(async () => { differs = []; return {}; });
    const qc = new QueryClient({ defaultOptions: stale });
    render(
      <QueryClientProvider client={qc}>
        <SpecEvidence projectId="p" slug="arch" title="Arch" body="" specVersion="1.0" canWrite />
      </QueryClientProvider>,
    );
    const rule = (await screen.findByLabelText("Rule")) as HTMLSelectElement;
    expect([...rule.options].map((o) => o.value)).toEqual(["", "r1"]);
    fireEvent.change(rule, { target: { value: "r1" } });
    fireEvent.change(screen.getByLabelText("Reason"), { target: { value: "spec is wrong" } });
    fireEvent.change(screen.getByLabelText("End date"), { target: { value: "2027-02-01" } });
    fireEvent.click(screen.getByText("Accept the risk", { selector: "button" }));
    await waitFor(() => expect(acceptSpecVerdictRisk).toHaveBeenCalled());
    await waitFor(() => expect(screen.queryByTestId("accept-risk")).toBeNull());
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    fireEvent.click(await screen.findByTestId("level-enforce"));
    await waitFor(() => expect(confirm).toHaveBeenCalled());
    expect(String(confirm.mock.calls[0][0])).not.toMatch(/rule 'r1' differs/);
    confirm.mockRestore();
  });
});

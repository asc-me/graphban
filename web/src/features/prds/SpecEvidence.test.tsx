import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { SpecDesignEvidence, SpecDesignSummary } from "@/lib/api";
import { addDiagramLines, DesignSummary, SpecEvidenceView } from "@/features/prds/SpecEvidence";

afterEach(cleanup);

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
    const tags = screen.getAllByTestId("who-tag").map((e) => e.textContent);
    expect(tags).toEqual(["Agent can do this", "Needs a person"]);
  });

  it("a member who cannot edit gets no buttons, only the words", () => {
    const ev = withTodo(clear(), ["fix_labels", "agent"], ["settle_match", "agent"]);
    render(<SpecEvidenceView ev={ev} canEdit={false} />);
    expect(screen.queryAllByTestId("todo-button")).toHaveLength(0);
    expect(screen.getAllByTestId("needs-editor")).toHaveLength(2);
  });

  it("shows no button for an action with no route behind it", () => {
    render(<SpecEvidenceView ev={withTodo(clear(), ["run_scan", "agent"])} canEdit />);
    expect(screen.queryByTestId("todo-button")).toBeNull();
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
    expect((screen.getByTestId("review-commit") as HTMLInputElement).value).toBe("7c1e0b9");
    expect(onReview).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("review-record"));
    await waitFor(() => expect(onReview).toHaveBeenCalledWith("7c1e0b9"));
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
    unmount();
    const bad = clear(); bad.labels = { ...bad.labels, status: "incomplete" };
    render(<SpecEvidenceView ev={bad} canEdit />);
    expect(screen.getByTestId("labels-state").dataset.tone).toBe("unknown");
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
    // The five checks themselves always report only.
    for (const id of ["approval", "current", "match", "labels", "rules"]) {
      expect(screen.getByTestId(`check-${id}`).querySelector("[data-level]")!.getAttribute("data-level")).toBe("report");
    }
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

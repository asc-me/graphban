// GRPH-3522 (PRD GRPH-P164 "Planner line"): one line above the rooms, details on request.
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { PlannerStrip } from "@/features/live/PlannerStrip";
import { latestDispatch, onlinePlanners, plannerDecisions, plannerQueue } from "@/features/live/liveUtils";
import type {
  LiveAgent,
  LiveBoard,
  LiveDelegationRow,
  LiveFeed,
  LiveFeedRow,
  LiveRoom,
  LiveUnheldTicket,
  LiveUser,
} from "@/lib/types";
import { LIVE_STAGES } from "@/lib/types";

afterEach(() => cleanup());

function agent(id: string, over: Partial<LiveAgent> = {}): LiveAgent {
  return {
    id, key: id.toUpperCase(), label: id, role: "worker", vendor: "anthropic", model: "opus",
    state: "working", last_seen_at: "2026-12-31T11:59:00Z", worktree: null, branch: null,
    branch_orphaned: false, last_call: null, calls_in_window: 0, silence_seconds: null,
    call_state: "never", status: null, status_state: "unreported", file_state: "unreserved",
    files: [], holdings: [], ...over,
  };
}

function unheld(id: string, status = "next"): LiveUnheldTicket {
  return {
    id, title: `title ${id}`, status, stage: "plan", blocked: false, question_state: null,
    sort_order: 0, number: Number(id.split("-")[1]), kind: "feature", prd: null, line: null,
  };
}

function board(agents: LiveAgent[], over: Partial<LiveBoard> = {}): LiveBoard {
  const users: LiveUser[] = agents.length
    ? [{
        user_id: "u1", label: "Blair", initials: "BL", color: null, online: agents.length,
        total: agents.length, unattributed_calls: 0, unattributed_by_key: [], agents,
      }]
    : [];
  return {
    served_at: "2026-12-31T12:00:00Z", heartbeat_interval_seconds: 50, presence_ttl_seconds: 150,
    truncated: false, total_agents: agents.length, online_agents: agents.length,
    unattributed_count: 0, by_role: {}, roles: ["planner", "worker"], window_seconds: 500,
    retention_days: 7, users, user_counts: [],
    stages: LIVE_STAGES.map((stage) => ({ stage, agents: 0 })),
    ...over,
  };
}

function room(
  name: string,
  agents: LiveAgent[],
  over: Partial<LiveRoom> = {},
): LiveRoom {
  return {
    project_id: name.toLowerCase(), name, direction: "self", board: board(agents), ...over,
  };
}

function feed(rows: Partial<LiveFeedRow>[]): LiveFeed {
  return {
    served_at: "2026-12-31T12:00:00Z",
    retention_days: 7,
    state: "ok",
    rows: rows.map((r, i) => ({
      id: i + 1, at: "2026-12-31T11:59:00Z", source: "observed", tool: "get_item_details",
      target: "", ok: true, write: false, ...r,
    })),
  };
}

function delegationRow(over: Partial<LiveDelegationRow> = {}): LiveDelegationRow {
  return {
    id: "d1", item: "CORE-102", state: "open", lane: "backend", requested_tier: "cheap",
    declared_tier: null, declared_model: null, mismatch: false, delegated_by: "CORE-A1",
    agent_id: null, linked_by: null, outcome: null, closed_reason: null, closed_by: null,
    note: "", created_at: "2026-12-31T11:58:00Z", claimed_at: null, age_seconds: 120,
    ...over,
  };
}

function planner(rooms: LiveRoom[], feed?: LiveFeed) {
  render(<PlannerStrip rooms={rooms} feed={feed} servedAt="2026-12-31T12:00:00Z" />);
  return within(screen.getByRole("region", { name: "Planner strip" }));
}

describe("Planner line (GRPH-3522)", () => {
  it("closed, renders as one strip with its mark, queue and latest dispatch, and no lists", () => {
    const p = agent("planner-1", {
      role: "planner", label: "planner-1",
      delegations: { open: 1, claimed: 0, finished: 0, expired: 0, closed: 0, oldest_open_seconds: 120, rows: [delegationRow()] },
    });
    const r = room("Core", [p], { unheld: { cap: 20, tickets: [unheld("CORE-101"), unheld("CORE-102")], totals: {} } });
    const strip = planner([r]);
    expect(strip.getByTestId("planner-mark")).toHaveTextContent("P");
    expect(strip.getByTestId("planner-name")).toHaveTextContent("planner-1");
    expect(strip.getByTestId("planner-queue")).toHaveTextContent("2 tickets queued across 1 project");
    expect(strip.getByTestId("planner-latest-dispatch")).toHaveTextContent("planner-1 sent to CORE-102");
    expect(strip.queryByTestId("planner-detail")).toBeNull();
    expect(strip.queryByTestId("planner-allocated")).toBeNull();
    expect(strip.queryByTestId("planner-decision")).toBeNull();
    expect(strip.queryByTestId("planner-held")).toBeNull();
  });

  it("Planner detail opens the three lists and reports its state with aria-expanded", () => {
    const p = agent("planner-1", { role: "planner" });
    const r = room("Core", [p]);
    const strip = planner([r]);
    const button = strip.getByRole("button", { name: "Planner detail" });
    expect(button).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(button);
    expect(strip.getByRole("button", { name: "Hide planner detail" })).toHaveAttribute("aria-expanded", "true");
    const detail = strip.getByTestId("planner-detail");
    expect(within(detail).getByRole("region", { name: "Allocated" })).toBeInTheDocument();
    expect(within(detail).getByRole("region", { name: "Latest decisions" })).toBeInTheDocument();
    expect(within(detail).getByRole("region", { name: "Held back" })).toBeInTheDocument();
  });

  it("names a drain that did not report its held tickets as not reported", () => {
    const p = agent("planner-1", { role: "planner" });
    const r = room("Core", [p], {
      board: board([p], {
        held: [{ drain: "wave-b", prd_id: null, reported: false, items: null, posted_at: null }],
      }),
    });
    const strip = planner([r]);
    fireEvent.click(strip.getByRole("button", { name: "Planner detail" }));
    const held = within(strip.getByRole("region", { name: "Held back" }));
    expect(held.getByTestId("planner-held")).toHaveTextContent("wave-b: not reported");
  });

  it("lists allocated agent, ticket and room, and held tickets with reasons", () => {
    const p = agent("planner-1", {
      role: "planner",
      delegations: { open: 1, claimed: 0, finished: 0, expired: 0, closed: 0, oldest_open_seconds: 120, rows: [delegationRow({ agent_id: "review-2" })] },
    });
    const r = room("Core Platform", [p], {
      board: board([p], {
        held: [{
          drain: "wave-a", prd_id: "CORE-P1", reported: true, posted_at: null,
          items: [{ item: "CORE-4", kind: "contention", detail: "shares api.ts with CORE-2" }],
        }],
      }),
    });
    const strip = planner([r]);
    fireEvent.click(strip.getByRole("button", { name: "Planner detail" }));
    const allocated = strip.getByTestId("planner-allocated");
    expect(allocated).toHaveTextContent("review-2");
    expect(allocated).toHaveTextContent("CORE-102");
    expect(allocated).toHaveTextContent("Core Platform");
    const held = strip.getByTestId("planner-held");
    expect(held).toHaveTextContent("CORE-4 held: shares api.ts with CORE-2 (contention)");
  });

  it("marks an unassigned allocation as unassigned instead of naming its delegator", () => {
    const p = agent("planner-1", {
      role: "planner",
      delegations: { open: 1, claimed: 0, finished: 0, expired: 0, closed: 0, oldest_open_seconds: 120, rows: [delegationRow()] },
    });
    const r = room("Core Platform", [p]);
    const strip = planner([r]);
    fireEvent.click(strip.getByRole("button", { name: "Planner detail" }));
    const allocatedRegion = within(strip.getByRole("region", { name: "Allocated" }));
    expect(allocatedRegion.getByTestId("planner-allocated")).toHaveTextContent("unassigned");
    expect(allocatedRegion.getByTestId("planner-allocated")).toHaveTextContent("CORE-102");
    expect(allocatedRegion.getByTestId("planner-allocated")).toHaveTextContent("Core Platform");
    expect(allocatedRegion.queryByText("planner-1")).toBeNull();
  });

  it("with no planner online says so and does not show a queue of 0 as a planner's", () => {
    const strip = planner([room("Core", [agent("builder-1")])]);
    expect(strip.getByTestId("planner-none")).toHaveTextContent("No planner online");
    expect(strip.queryByTestId("planner-queue")).toBeNull();
    expect(strip.queryByText(/tickets queued/)).toBeNull();
  });

  it("with three planners names the most recent and says there are 2 more", () => {
    const p1 = agent("planner-1", { role: "planner", last_seen_at: "2026-12-31T10:00:00Z" });
    const p2 = agent("planner-2", { role: "planner", last_call: { tool: "delegate", target: "CORE-1", at: "2026-12-31T11:59:30Z", ok: true } });
    const p3 = agent("planner-3", { role: "planner", last_seen_at: "2026-12-31T11:30:00Z" });
    const strip = planner([room("Core", [p1, p2, p3])]);
    expect(strip.getByTestId("planner-name")).toHaveTextContent("planner-2");
    expect(strip.getByTestId("planner-more")).toHaveTextContent("2 more");
    expect(onlinePlanners([{ board: board([p1, p2, p3]) }]).map((p) => p.id)).toEqual([
      "planner-2", "planner-3", "planner-1",
    ]);
  });

  it("latest decisions come from planner calls already in the feed, worded by plannerVerb", () => {
    const p = agent("planner-1", { role: "planner" });
    const f = feed([
      { tool: "delegate", target: "CORE-102", write: true, agent_label: "planner-1" },
      { tool: "get_item_details", target: "CORE-103", agent_label: "worker-1" },
      { tool: "release_item", target: "CORE-104", write: true, agent_label: "planner-1" },
    ]);
    const strip = planner([room("Core", [p])], f);
    fireEvent.click(strip.getByRole("button", { name: "Planner detail" }));
    const decisions = strip.getAllByTestId("planner-decision");
    expect(decisions).toHaveLength(2);
    expect(decisions[0]).toHaveTextContent("allocate");
    expect(decisions[0]).toHaveTextContent("CORE-102");
    expect(decisions[1]).toHaveTextContent("hold");
    expect(strip.queryByText("CORE-103")).toBeNull();
    expect(plannerDecisions(f.rows).map((d) => d.verb)).toEqual(["allocate", "hold"]);
  });

  it("latest dispatch and queue helpers read every visible room", () => {
    const r1 = room("Core", [], {
      unheld: { cap: 20, tickets: [unheld("CORE-1")], totals: {} },
    });
    const r2 = room("Side", [], {
      unheld: { cap: 20, tickets: [unheld("SIDE-1"), unheld("SIDE-2")], totals: { plan: { total: 4, backlog: 1 } } },
    });
    expect(plannerQueue([r1, r2])).toEqual({ tickets: 5, projects: 2 });
    const d1 = agent("a1", { delegations: { open: 1, claimed: 0, finished: 0, expired: 0, closed: 0, oldest_open_seconds: 1, rows: [delegationRow({ id: "old", item: "CORE-1", created_at: "2026-12-31T10:00:00Z" })] } });
    const d2 = agent("a2", { delegations: { open: 1, claimed: 0, finished: 0, expired: 0, closed: 0, oldest_open_seconds: 1, rows: [delegationRow({ id: "new", item: "CORE-2", created_at: "2026-12-31T11:00:00Z" })] } });
    const latest = latestDispatch([
      { name: "Core", board: board([d1]) },
      { name: "Side", board: board([d2]) },
    ]);
    expect(latest?.row.item).toBe("CORE-2");
  });
});

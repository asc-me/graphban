// GRPH-3521 (PRD GRPH-P164 "PRDs and maintenance"): PRD and maintenance lanes in a room.
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { PrdLanes } from "@/features/live/PrdLanes";
import { Room } from "@/features/live/Room";
import { LIVE_FIXTURE_ROOMS } from "@/features/live/liveFixture";
import { type RoomTicket, prdLanes, roomTickets } from "@/features/live/liveUtils";
import {
  LIVE_STAGES,
  type LiveAgent,
  type LiveBoard,
  type LiveRoom,
  type LiveRoomProgress,
  type LiveRoomPrd,
} from "@/lib/types";

afterEach(() => cleanup());

let n = 0;
function ticket(over: Partial<RoomTicket> = {}): RoomTicket {
  n += 1;
  const id = over.id ?? `CORE-${n}`;
  return {
    id, title: `title ${id}`, status: "in_progress", stage: "build", held: true,
    holderId: "a1", holderLabel: "builder-1", vendor: "anthropic", model: "opus",
    builder: { id: "a1", label: "builder-1", vendor: "anthropic", model: "opus" },
    reviewer: null, bounces: 0, escalated: false, blocked: false, questionState: null,
    sortOrder: null, number: Number(id.split("-")[1] ?? n), prd: null, line: null, kind: "feature",
    ...over,
  };
}

function prd(key: string, over: Partial<LiveRoomPrd> = {}): LiveRoomPrd {
  return {
    key, title: `Title of ${key}`, done: 1, total: 3, last_activity_at: "2026-12-30T12:00:00Z",
    ...over,
  };
}

/** A full LiveRoom read carrying the same tickets as the board, for rendering through Room. */
function roomFor(
  tickets: RoomTicket[],
  prds: LiveRoomPrd[],
  maintenance: LiveRoomProgress | null,
): LiveRoom {
  const holdings = tickets.map((t) => ({
    id: t.id, title: t.title, status: t.status, phase: "building", phase_basis: "x",
    pr: { state: "unrecorded" as const }, stage: t.stage, blocked: t.blocked,
    bounces: t.bounces, escalated: t.escalated, sort_order: t.sortOrder ?? 0,
    number: t.number, kind: t.kind, prd: t.prd, line: t.line, hold: "build" as const,
    question_state: t.questionState,
  }));
  const agent: LiveAgent = {
    id: "a1", key: "A1", label: "builder-1", role: "worker", vendor: "anthropic", model: "opus",
    state: "working", last_seen_at: "2026-12-31T12:00:00Z", worktree: null, branch: null,
    branch_orphaned: false, last_call: null, calls_in_window: 0, silence_seconds: null,
    call_state: "never", status: null, status_state: "unreported", file_state: "unreserved",
    files: [], holdings,
  };
  const board: LiveBoard = {
    served_at: "2026-12-31T12:00:00Z", heartbeat_interval_seconds: 50, presence_ttl_seconds: 150,
    truncated: false, total_agents: 1, online_agents: 1, unattributed_count: 0, by_role: {},
    roles: ["planner", "worker"], window_seconds: 500, retention_days: 7,
    users: [{
      user_id: "u1", label: "Blair", initials: "BL", color: null, online: 1, total: 1,
      unattributed_calls: 0, unattributed_by_key: [], agents: [agent],
    }],
    user_counts: [],
    stages: LIVE_STAGES.map((stage) => ({ stage, agents: stage === "build" ? 1 : 0 })),
  };
  return {
    project_id: "core", name: "Core", direction: "self", board, prds, maintenance,
    unheld: { cap: 20, tickets: [], totals: {} },
  };
}

function renderLanes(
  tickets: RoomTicket[],
  prds?: LiveRoomPrd[],
  maintenance?: LiveRoomProgress | null,
  over: Partial<Parameters<typeof PrdLanes>[0]> = {},
) {
  const onOpenRoom = vi.fn();
  const view = render(
    <PrdLanes
      tickets={tickets}
      prds={prds}
      maintenance={maintenance}
      moved={new Set()}
      reduced={false}
      onOpenRoom={onOpenRoom}
      {...over}
    />,
  );
  return { ...view, onOpenRoom };
}

describe("PRD and maintenance lanes (GRPH-3521)", () => {
  it("renders two PRD lanes and a maintenance lane last, labelled Maintenance", () => {
    renderLanes(
      [
        ticket({ id: "CORE-1", prd: "CORE-P1", stage: "build" }),
        ticket({ id: "CORE-2", prd: "CORE-P2", stage: "review", status: "review" }),
        ticket({ id: "CORE-3", kind: "fix", line: "CORE-L1", stage: "plan" }),
      ],
      [prd("CORE-P1"), prd("CORE-P2")],
      { done: 0, total: 1, last_activity_at: "2026-12-30T12:00:00Z" },
    );
    const lanes = screen.getAllByTestId("room-prd");
    expect(lanes).toHaveLength(3);
    expect(lanes.map((l) => l.getAttribute("data-prd"))).toEqual([
      "CORE-P1", "CORE-P2", "Maintenance line",
    ]);
    expect(lanes[2]).toHaveAttribute("data-kind", "maintenance");
    expect(lanes[2]).toHaveTextContent(/Maintenance/i);
    expect(within(lanes[2]!).getByText("CORE-3")).toBeInTheDocument();
  });

  it("a lane shows its PRD's title and its done and total counts from the read", () => {
    renderLanes(
      [ticket({ id: "CORE-1", prd: "CORE-P1", stage: "build" })],
      [prd("CORE-P1", { title: "Custom rules on the map", done: 2, total: 5 })],
    );
    const lane = screen.getByTestId("room-prd");
    expect(lane).toHaveAttribute("data-done", "2");
    expect(lane).toHaveAttribute("data-total", "5");
    expect(lane).toHaveTextContent("Custom rules on the map");
    expect(lane).toHaveTextContent("CORE-P1");
    expect(lane).toHaveTextContent("2/5 done");
  });

  it("shows absent read progress as not reported, never 0/0", () => {
    renderLanes([ticket({ id: "CORE-1", prd: "CORE-P1", stage: "build" })]);
    const lane = screen.getByTestId("room-prd");
    expect(lane).toHaveTextContent("done not reported");
    expect(lane).not.toHaveTextContent("0/0");
  });

  it("orders seven PRDs by most recent activity, shows five, and offers +2 more PRDs", () => {
    const tickets = Array.from({ length: 7 }, (_, i) =>
      ticket({ id: `CORE-${10 + i}`, prd: `CORE-P${i + 1}`, stage: "build" }),
    );
    const prds = Array.from({ length: 7 }, (_, i) =>
      prd(`CORE-P${i + 1}`, {
        // P7 is the most recent, P1 the oldest.
        last_activity_at: `2026-12-${String(20 + i).padStart(2, "0")}T12:00:00Z`,
      }),
    );
    const { onOpenRoom } = renderLanes(tickets, prds);
    const lanes = screen.getAllByTestId("room-prd");
    expect(lanes).toHaveLength(5);
    expect(lanes.map((l) => l.getAttribute("data-prd"))).toEqual([
      "CORE-P7", "CORE-P6", "CORE-P5", "CORE-P4", "CORE-P3",
    ]);
    const more = screen.getByRole("button", { name: "+2 more PRDs" });
    expect(more.className).toContain("border-control");
    fireEvent.click(more);
    expect(onOpenRoom).toHaveBeenCalledTimes(1);
  });

  it("keeps a ticket on neither a PRD nor the line visible on the maintenance lane", () => {
    renderLanes([
      ticket({ id: "CORE-1", prd: "CORE-P1", stage: "build" }),
      ticket({ id: "CORE-2", prd: null, line: null, kind: "chore", stage: "merge" }),
    ], [prd("CORE-P1")]);
    const lanes = screen.getAllByTestId("room-prd");
    expect(lanes.at(-1)).toHaveAttribute("data-prd", "Maintenance line");
    expect(within(lanes.at(-1)!).getByText("CORE-2")).toBeInTheDocument();
  });

  it("puts the maintenance lane last even when its activity is newer than a PRD", () => {
    renderLanes(
      [
        ticket({ id: "CORE-1", prd: "CORE-P1", stage: "build" }),
        ticket({ id: "CORE-3", kind: "fix", line: "CORE-L1", stage: "plan" }),
      ],
      [prd("CORE-P1", { last_activity_at: "2026-12-01T12:00:00Z" })],
      { done: 1, total: 2, last_activity_at: "2026-12-31T12:00:00Z" },
    );
    expect(screen.getAllByTestId("room-prd").map((l) => l.getAttribute("data-prd"))).toEqual([
      "CORE-P1", "Maintenance line",
    ]);
  });

  it("keeps the maintenance lane last after +N more PRDs when many PRDs are hidden", () => {
    const tickets = Array.from({ length: 7 }, (_, i) =>
      ticket({ id: `CORE-${10 + i}`, prd: `CORE-P${i + 1}`, stage: "build" }),
    );
    const prds = Array.from({ length: 7 }, (_, i) =>
      prd(`CORE-P${i + 1}`, { last_activity_at: `2026-12-${String(10 + i)}T00:00:00Z` }),
    );
    tickets.push(ticket({ id: "CORE-99", kind: "fix", line: "CORE-L1", stage: "plan" }));
    renderLanes(tickets, prds, { done: 0, total: 1, last_activity_at: null });
    const lanes = screen.getAllByTestId("room-prd");
    expect(lanes).toHaveLength(6);
    expect(lanes.at(-1)).toHaveAttribute("data-prd", "Maintenance line");
    expect(screen.getByRole("button", { name: "+2 more PRDs" })).toBeInTheDocument();
  });

  it("reads PRD titles, counts and order and maintenance progress through Room", () => {
    const room = roomFor(
      [
        ticket({ id: "CORE-1", prd: "CORE-P1", stage: "build" }),
        ticket({ id: "CORE-2", prd: "CORE-P2", stage: "review", status: "review" }),
        ticket({ id: "CORE-3", kind: "fix", line: "CORE-L1", stage: "plan" }),
        ticket({ id: "CORE-4", prd: null, line: null, kind: "chore", stage: "merge" }),
      ],
      [
        prd("CORE-P1", { title: "Oldest PRD", done: 1, total: 2, last_activity_at: "2026-12-01T00:00:00Z" }),
        prd("CORE-P2", { title: "Newest PRD", done: 2, total: 5, last_activity_at: "2026-12-03T00:00:00Z" }),
      ],
      { done: 3, total: 4, last_activity_at: "2026-12-31T00:00:00Z" },
    );
    render(
      <Room
        room={room}
        tag="CORE"
        links={{ to: [], from: [] }}
        initialView="prd"
        open={false}
        moved={new Set()}
        reduced={false}
        onOpenAlone={vi.fn()}
        onHide={vi.fn()}
      />,
    );
    const lanes = screen.getAllByTestId("room-prd");
    expect(lanes.map((l) => l.getAttribute("data-prd"))).toEqual([
      "CORE-P2", "CORE-P1", "Maintenance line",
    ]);
    const lane = (key: string) => lanes.find((l) => l.getAttribute("data-prd") === key)!;
    expect(within(lane("CORE-P2")).getByTestId("lane-title")).toHaveTextContent("Newest PRD");
    expect(lane("CORE-P2")).toHaveAttribute("data-done", "2");
    expect(lane("CORE-P2")).toHaveAttribute("data-total", "5");
    expect(lane("CORE-P2")).toHaveTextContent("2/5 done");
    expect(within(lane("CORE-P1")).getByTestId("lane-title")).toHaveTextContent("Oldest PRD");
    expect(lane("CORE-P1")).toHaveTextContent("1/2 done");
    const maint = lane("Maintenance line");
    expect(within(maint).getByTestId("lane-title")).toHaveTextContent("Fixes with no PRD");
    expect(maint).toHaveAttribute("data-done", "3");
    expect(maint).toHaveAttribute("data-total", "4");
    expect(maint).toHaveTextContent("3/4 done");
    expect(within(maint).getByText("CORE-3")).toBeInTheDocument();
    expect(within(maint).getByText("CORE-4")).toBeInTheDocument();
  });

  it("sits on the station grid, with a dashed line in each lane and seven column lines", () => {
    renderLanes([ticket({ id: "CORE-1", prd: "CORE-P1", stage: "build" })], [prd("CORE-P1")]);
    expect(screen.getByTestId("prd-lanes").className).toContain("live-floor-grid");
    const columns = screen.getAllByTestId("lane-column-line");
    expect(columns).toHaveLength(7);
    expect(columns.map((c) => c.getAttribute("data-stage"))).toEqual([...LIVE_STAGES]);
    for (const col of columns) expect(col.className).toContain("live-lane-col-line");
    for (const lane of screen.getAllByTestId("room-prd")) {
      const belt = within(lane).getByTestId("lane-belt");
      expect(belt).toHaveClass("live-lane-belt");
    }
  });

  it("places tickets in their stage columns and uses the station pill", () => {
    renderLanes([ticket({ id: "CORE-1", prd: "CORE-P1", stage: "review", status: "review" })], [prd("CORE-P1")]);
    const cell = screen.getAllByTestId("lane-stage").find((c) => c.getAttribute("data-stage") === "review")!;
    const pill = within(cell).getByTestId("room-ticket");
    expect(pill).toHaveAttribute("data-ticket", "CORE-1");
    expect(pill).toHaveClass("live-pill");
  });

  it("the fixture's PRD progress matches the rooms rule: every listed PRD has open work", () => {
    for (const room of LIVE_FIXTURE_ROOMS.rooms) {
      const tickets = roomTickets(room.board, room.unheld);
      for (const p of room.prds ?? []) {
        const open = tickets.filter((t) => t.prd === p.key && t.status !== "done");
        expect(open.length, `${room.project_id} ${p.key} has no open ticket`).toBeGreaterThan(0);
        expect(p.done).toBeLessThanOrEqual(p.total);
        expect(p.total).toBeGreaterThanOrEqual(tickets.filter((t) => t.prd === p.key).length);
      }
    }
  });

  it("prdLanes caps PRDs at five and counts the hidden PRDs only", () => {
    const tickets = Array.from({ length: 7 }, (_, i) =>
      ticket({ id: `CORE-${100 + i}`, prd: `CORE-P${i + 1}`, stage: "build" }),
    );
    const prds = Array.from({ length: 7 }, (_, i) =>
      prd(`CORE-P${i + 1}`, { last_activity_at: `2026-12-${String(10 + i)}T00:00:00Z` }),
    );
    const out = prdLanes(tickets, prds, null);
    expect(out.lanes).toHaveLength(5);
    expect(out.morePrds).toBe(2);
  });
});

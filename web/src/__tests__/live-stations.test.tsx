// GRPH-3519 (PRD GRPH-P164 "Stations and conveyor"): a room's seven stations, walkway and pills.
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { Room } from "@/features/live/Room";
import { Stations } from "@/features/live/Stations";
import { type RoomTicket, ticketsByStage } from "@/features/live/liveUtils";
import type { LiveBoard, LiveRoom, LiveStage } from "@/lib/types";
import { LIVE_STAGES } from "@/lib/types";

afterEach(() => cleanup());

let n = 0;
function ticket(over: Partial<RoomTicket> = {}): RoomTicket {
  n += 1;
  const id = over.id ?? `CORE-${n}`;
  const stage = over.stage ?? "build";
  return {
    id, title: `title ${id}`, status: "in_progress", stage, held: true,
    holderId: "a1", holderLabel: "builder-1", vendor: "anthropic", model: "opus",
    builder: { id: "a1", label: "builder-1", vendor: "anthropic", model: "opus" },
    reviewer: null, bounces: 0, escalated: false, blocked: false, questionState: null,
    sortOrder: null, number: Number(id.split("-")[1] ?? n), prd: null, line: null, kind: "feature",
    ...over,
  };
}

function board(tickets: RoomTicket[], over: Partial<LiveBoard> = {}): LiveBoard {
  return {
    served_at: "2026-12-31T12:00:00Z", heartbeat_interval_seconds: 50, presence_ttl_seconds: 150,
    truncated: false, total_agents: 1, online_agents: 1, unattributed_count: 0, by_role: {},
    roles: ["planner", "worker"], window_seconds: 500, retention_days: 7,
    users: tickets.some((t) => t.held) ? [{
      user_id: "u1", label: "Blair", initials: "BL", color: null, online: 1, total: 1,
      unattributed_calls: 0, unattributed_by_key: [],
      agents: [{
        id: "a1", key: "A1", label: "builder-1", role: "worker", vendor: "anthropic", model: "opus",
        state: "working", last_seen_at: "2026-12-31T12:00:00Z", worktree: null, branch: null,
        branch_orphaned: false, last_call: null, calls_in_window: 0, silence_seconds: null,
        call_state: "never", status: null, status_state: "unreported", file_state: "unreserved",
        files: [], holdings: tickets.filter((t) => t.held && t.holderId === "a1").map((t) => ({
          id: t.id, title: t.title, status: t.status, phase: "building", phase_basis: "x",
          pr: { state: "unrecorded" as const }, stage: t.stage, blocked: t.blocked,
          bounces: t.bounces, escalated: t.escalated, sort_order: t.sortOrder ?? 0,
          number: t.number, kind: t.kind, prd: t.prd, line: t.line, hold: "build",
          question_state: t.questionState,
        })),
      }],
    }] : [],
    user_counts: [],
    stages: LIVE_STAGES.map((stage) => ({ stage, agents: stage === "build" ? 1 : 0 })),
    ...over,
  };
}

function renderStations(tickets: RoomTicket[], over: Partial<Parameters<typeof Stations>[0]> = {}) {
  const onOpenRoom = vi.fn();
  const view = render(
    <Stations
      tickets={tickets}
      unheld={{ cap: 20, tickets: [], totals: {} }}
      stages={LIVE_STAGES.map((stage) => ({ stage, agents: stage === "build" ? 1 : 0 }))}
      doneToday={12}
      moved={new Set()}
      reduced={false}
      onOpenRoom={onOpenRoom}
      {...over}
    />,
  );
  return { ...view, onOpenRoom };
}

function station(stage: LiveStage): HTMLElement {
  const el = document.querySelector<HTMLElement>(`[data-testid="station"][data-stage="${stage}"]`);
  if (!el) throw new Error(`no station ${stage}`);
  return el;
}

describe("Room stations (GRPH-3519)", () => {
  it("draws one station per API stage, in the order the schema gives", () => {
    renderStations([]);
    expect(screen.getAllByTestId("station").map((s) => s.getAttribute("data-stage"))).toEqual([...LIVE_STAGES]);
    expect(screen.getAllByTestId("station")).toHaveLength(LIVE_STAGES.length);
  });

  it("renders each ticket at the station of the stage the read returned", () => {
    const tickets = LIVE_STAGES.filter((s) => s !== "release").map((stage) =>
      ticket({ id: `CORE-${stage}`, stage, status: stage === "review" ? "review" : "in_progress" }),
    );
    renderStations(tickets);
    for (const t of tickets) {
      const at = station(t.stage!);
      expect(within(at).getByText(t.id)).toBeInTheDocument();
    }
    expect(ticketsByStage(tickets).release).toHaveLength(0);
    expect(within(station("release")).queryAllByTestId("room-ticket")).toHaveLength(0);
  });

  it("shows a station's name and how many agents work there now", () => {
    renderStations([]);
    const build = station("build");
    expect(within(build).getByTestId("station-name")).toHaveTextContent("Build");
    expect(within(build).getByTestId("station-agents")).toHaveTextContent("1 agent");
    expect(within(build).getByTestId("station-bar")).toBeInTheDocument();
    expect(within(station("plan")).getByTestId("station-agents")).toHaveTextContent("0 agents");
  });

  it("shows at most four pills, then +N more which opens the room", () => {
    const tickets = Array.from({ length: 6 }, (_, i) => ticket({ id: `CORE-${100 + i}`, stage: "build" }));
    const { onOpenRoom } = renderStations(tickets);
    const build = station("build");
    expect(within(build).getAllByTestId("room-ticket")).toHaveLength(4);
    const more = within(build).getByRole("button", { name: "+2 more" });
    expect(more.className).toContain("border-control");
    expect(more.className).not.toMatch(/\bborder-line/);
    fireEvent.click(more);
    expect(onOpenRoom).toHaveBeenCalledTimes(1);
  });

  it("centres a station's pills and draws an occupied station on a lighter outline", () => {
    renderStations([
      ticket({ id: "CORE-20", stage: "plan" }),
      ticket({ id: "CORE-21", stage: "review", status: "review" }),
      ticket({
        id: "CORE-22", stage: "build", status: "blocked", blocked: true, questionState: "response_needed",
      }),
    ]);
    const plan = station("plan");
    const review = station("review");
    const spec = station("spec");
    const build = station("build");
    const release = station("release");
    expect(within(plan).getByTestId("station-pills").className).toContain("justify-center");
    expect(plan.className).toContain("border-line-3");
    expect(plan.className).not.toContain("border-line-2");
    expect(review.className).toContain("border-line-3");
    expect(spec.className).toContain("border-line-2");
    expect(spec.className).not.toContain("border-line-3");
    expect(build.className).toContain("border-st-needs_you");
    expect(build.className).not.toContain("border-line-3");
    expect(release.className).toContain("border-dashed");
    expect(release.className).toContain("border-line-3");
  });

  it("pressing +2 more in a room opens that room alone", () => {
    const tickets = Array.from({ length: 6 }, (_, i) => ticket({ id: `CORE-${200 + i}`, stage: "build" }));
    const room: LiveRoom = { project_id: "core", name: "Core", direction: "self", board: board(tickets) };
    const onOpenAlone = vi.fn();
    render(
      <Room
        room={room}
        tag="CORE"
        links={{ to: [], from: [] }}
        initialView="stage"
        open={false}
        moved={new Set()}
        reduced={false}
        onOpenAlone={onOpenAlone}
        onHide={vi.fn()}
      />,
    );
    const build = station("build");
    expect(within(build).getAllByTestId("room-ticket")).toHaveLength(4);
    fireEvent.click(within(build).getByRole("button", { name: "+2 more" }));
    expect(onOpenAlone).toHaveBeenCalledTimes(1);
  });

  it("draws Release empty with a visible dashed outline", () => {
    renderStations([ticket({ id: "CORE-9", stage: "release" })]);
    const release = station("release");
    expect(release.className).toContain("border-dashed");
    expect(release.className).toContain("border-line-3");
    expect(within(release).queryAllByTestId("room-ticket")).toHaveLength(0);
  });

  it("uses small rounded corners for a multi-line Review pill and full round ends otherwise", () => {
    renderStations([
      ticket({ id: "CORE-12", stage: "review", status: "review" }),
      ticket({ id: "CORE-13", stage: "build" }),
    ]);
    const review = within(station("review")).getByTestId("room-ticket");
    const build = within(station("build")).getByTestId("room-ticket");
    expect(review.className).toContain("rounded-md");
    expect(review.className).not.toContain("rounded-full");
    expect(build.className).toContain("rounded-full");
  });

  it("shows Done N from the read's done-today count, and says not reported when absent", () => {
    const { unmount } = renderStations([], { doneToday: 12 });
    expect(screen.getByTestId("walkway-done")).toHaveTextContent("Done 12");
    unmount();
    renderStations([], { doneToday: null });
    expect(screen.getByTestId("walkway-done")).toHaveTextContent("not reported");
  });

  it("draws a waiting ticket with a dashed ring and no face", () => {
    renderStations([ticket({ id: "CORE-7", stage: "plan", status: "next", held: false })]);
    const pill = within(station("plan")).getByTestId("room-ticket");
    expect(within(pill).getByTestId("ticket-pill-waiting")).toBeInTheDocument();
    expect(within(pill).queryAllByTestId("agent-face")).toHaveLength(0);
  });

  it("draws the holder's face with eyes, ticket id and bounce count on a working pill", () => {
    renderStations([ticket({ id: "CORE-8", stage: "build", bounces: 2 })]);
    const pill = within(station("build")).getByTestId("room-ticket");
    const face = within(pill).getByTestId("agent-face");
    expect(face.querySelector("[data-testid=agent-face-eyes]")).not.toBeNull();
    expect(within(pill).getByText("CORE-8")).toBeInTheDocument();
    expect(within(pill).getByTestId("ticket-chip-bounces")).toHaveTextContent("2");
  });

  it("shows the pair builder to reviewer at Review", () => {
    const t = ticket({
      id: "CORE-10", stage: "review", status: "review",
      builder: { id: "b1", label: "builder-1", vendor: "anthropic", model: "opus" },
      reviewer: { id: "r1", label: "reviewer-1", vendor: "openai", model: "gpt-5" },
    });
    renderStations([t]);
    const pill = within(station("review")).getByTestId("room-ticket");
    expect(within(pill).getByTestId("hand-off-builder")).toHaveAttribute("title", expect.stringContaining("builder-1"));
    expect(within(pill).getByTestId("hand-off-reviewer")).toHaveAttribute("title", expect.stringContaining("reviewer-1"));
  });

  it("keeps the state word in the DOM for screen readers and focuses the pill for sighted readers", () => {
    renderStations([ticket({ id: "CORE-11", stage: "build", status: "blocked", blocked: true, questionState: "response_needed" })]);
    const pill = within(station("build")).getByTestId("room-ticket");
    const word = within(pill).getByTestId("ticket-status");
    expect(word).toHaveTextContent("blocked (needs you)");
    expect(word.className).toContain("live-pill-state");
    expect(pill).toHaveAttribute("tabindex", "0");
    expect(within(pill).getByTestId("ticket-status")).toHaveAttribute("data-state", "blocked_needs_you");
  });
});

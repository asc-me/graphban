// GRPH-3520 (PRD GRPH-P164 "Stations and conveyor"): room movement.
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { Rooms } from "@/features/live/Rooms";
import type { LiveAgent, LiveBoard, LiveRoom, LiveStage, LiveUnheldTicket } from "@/lib/types";
import { LIVE_STAGES } from "@/lib/types";

afterEach(() => {
  cleanup();
  delete (window as { matchMedia?: unknown }).matchMedia;
  vi.restoreAllMocks();
});

function setReducedMotion(on: boolean) {
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    writable: true,
    value: (query: string) => ({
      matches: on && query.includes("reduce"), media: query, onchange: null,
      addEventListener: () => {}, removeEventListener: () => {},
      addListener: () => {}, removeListener: () => {}, dispatchEvent: () => false,
    }),
  });
}

interface TicketSpec {
  id: string;
  stage: LiveStage | null;
  held?: boolean;
  bounces?: number;
  escalated?: boolean;
  prd?: string | null;
}

function roomWith(specs: TicketSpec[]): LiveRoom {
  const held = specs.filter((s) => s.held !== false);
  const unheld = specs.filter((s) => s.held === false);
  const holdings = held.map((s) => ({
    id: s.id, title: `title ${s.id}`, status: "in_progress", phase: "building", phase_basis: "x",
    pr: { state: "unrecorded" as const }, stage: s.stage, blocked: false,
    bounces: s.bounces ?? 0, escalated: !!s.escalated, sort_order: 0,
    number: Number(s.id.split("-")[1]), kind: "feature", prd: s.prd ?? null, line: null,
    hold: "build" as const, question_state: null,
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
    truncated: false, total_agents: holdings.length ? 1 : 0, online_agents: holdings.length ? 1 : 0,
    unattributed_count: 0, by_role: {}, roles: ["planner", "worker"], window_seconds: 500,
    retention_days: 7,
    users: holdings.length
      ? [{
          user_id: "u1", label: "Blair", initials: "BL", color: null, online: 1, total: 1,
          unattributed_calls: 0, unattributed_by_key: [], agents: [agent],
        }]
      : [],
    user_counts: [],
    stages: LIVE_STAGES.map((stage) => ({ stage, agents: stage === "build" ? 1 : 0 })),
  };
  const unheldTickets: LiveUnheldTicket[] = unheld.map((s) => ({
    id: s.id, title: `title ${s.id}`, status: "next", stage: s.stage, blocked: false,
    question_state: null, sort_order: 0, number: Number(s.id.split("-")[1]), kind: "feature",
    prd: s.prd ?? null, line: null,
  }));
  return {
    project_id: "core",
    name: "Core",
    direction: "self",
    board,
    unheld: { cap: 20, tickets: unheldTickets, totals: {} },
  };
}

function renderRooms(rooms: LiveRoom[], over: Partial<Parameters<typeof Rooms>[0]> = {}) {
  return render(
    <Rooms
      rooms={rooms}
      initialView="stage"
      hidden={new Set()}
      onHide={vi.fn()}
      onShow={vi.fn()}
      {...over}
    />,
  );
}

function ticketEl(roomName: string, id: string): HTMLElement {
  const room = within(screen.getByRole("region", { name: `Room ${roomName}` }));
  return room.getAllByTestId("room-ticket").find((el) => el.getAttribute("data-ticket") === id)!;
}

function stageOf(id: string): string | null {
  const room = within(screen.getByRole("region", { name: "Room Core" }));
  const station = room.getAllByTestId("station").find((s) =>
    [...s.querySelectorAll<HTMLElement>('[data-testid="room-ticket"]')].some(
      (p) => p.getAttribute("data-ticket") === id,
    ),
  );
  return station?.getAttribute("data-stage") ?? null;
}

describe("Room movement (GRPH-3520)", () => {
  it("moves nothing on the first read", () => {
    setReducedMotion(false);
    renderRooms([roomWith([
      { id: "CORE-1", stage: "build" },
      { id: "CORE-2", stage: "plan", held: false },
    ])]);
    for (const id of ["CORE-1", "CORE-2"]) {
      const pill = ticketEl("Core", id);
      expect(pill).not.toHaveAttribute("data-travel");
      expect(pill).not.toHaveClass("live-travel");
      expect(within(pill).queryByTestId("ticket-ring")).toBeNull();
    }
    expect(screen.getByTestId("room-latest-change")).toHaveTextContent("");
  });

  it("a held and an unheld ticket that change stage travel and ring once, not on the next poll", async () => {
    setReducedMotion(false);
    const view = renderRooms([roomWith([
      { id: "CORE-1", stage: "build" },
      { id: "CORE-2", stage: "plan", held: false },
    ])]);
    view.rerender(
      <Rooms
        rooms={[roomWith([
          { id: "CORE-1", stage: "review" },
          { id: "CORE-2", stage: "build", held: false },
        ])]}
        initialView="stage"
        hidden={new Set()}
        onHide={vi.fn()}
        onShow={vi.fn()}
      />,
    );
    for (const [id, stage] of [["CORE-1", "review"], ["CORE-2", "build"]] as const) {
      await waitFor(() => {
        const pill = ticketEl("Core", id);
        expect(stageOf(id)).toBe(stage);
        expect(pill).toHaveAttribute("data-travel", "moving");
        expect(pill).toHaveClass("live-travel");
        expect(within(pill).getByTestId("ticket-ring")).toHaveAttribute("aria-hidden", "true");
      });
    }
    // The next poll reports the same stages: no travel class and no ring.
    view.rerender(
      <Rooms
        rooms={[roomWith([
          { id: "CORE-1", stage: "review" },
          { id: "CORE-2", stage: "build", held: false },
        ])]}
        initialView="stage"
        hidden={new Set()}
        onHide={vi.fn()}
        onShow={vi.fn()}
      />,
    );
    await waitFor(() => {
      for (const id of ["CORE-1", "CORE-2"]) {
        const pill = ticketEl("Core", id);
        expect(pill).not.toHaveAttribute("data-travel");
        expect(pill).not.toHaveClass("live-travel");
        expect(within(pill).queryByTestId("ticket-ring")).toBeNull();
      }
    });
  });

  it("the latest change line names the ticket and both stages, and only the latest polled stage", async () => {
    setReducedMotion(false);
    const view = renderRooms([roomWith([{ id: "CORE-1", stage: "build" }])]);
    view.rerender(
      <Rooms
        rooms={[roomWith([{ id: "CORE-1", stage: "merge" }])]}
        initialView="stage"
        hidden={new Set()}
        onHide={vi.fn()}
        onShow={vi.fn()}
      />,
    );
    const line = await screen.findByTestId("room-latest-change");
    await waitFor(() => expect(line).toHaveTextContent(/CORE-1/));
    expect(line).toHaveTextContent(/Build/);
    expect(line).toHaveTextContent(/Merge/);
    expect(line).not.toHaveTextContent(/Review/);
    expect(line).toHaveAttribute("data-kind", "hand-off");
  });

  it("after a bounce the line says bounced, with the ticket and both stages", async () => {
    setReducedMotion(false);
    const view = renderRooms([roomWith([{ id: "CORE-1", stage: "review", bounces: 0 }])]);
    view.rerender(
      <Rooms
        rooms={[roomWith([{ id: "CORE-1", stage: "build", bounces: 1 }])]}
        initialView="stage"
        hidden={new Set()}
        onHide={vi.fn()}
        onShow={vi.fn()}
      />,
    );
    const line = await screen.findByTestId("room-latest-change");
    await waitFor(() => expect(line).toHaveTextContent(/bounced/));
    expect(line).toHaveTextContent(/CORE-1/);
    expect(line).toHaveTextContent(/Review/);
    expect(line).toHaveTextContent(/Build/);
    expect(line).toHaveAttribute("data-kind", "bounced");
  });

  it("an escalation names the ticket and says escalated", async () => {
    setReducedMotion(false);
    const view = renderRooms([roomWith([{ id: "CORE-1", stage: "review", escalated: false }])]);
    view.rerender(
      <Rooms
        rooms={[roomWith([{ id: "CORE-1", stage: "review", escalated: true }])]}
        initialView="stage"
        hidden={new Set()}
        onHide={vi.fn()}
        onShow={vi.fn()}
      />,
    );
    const line = await screen.findByTestId("room-latest-change");
    await waitFor(() => expect(line).toHaveTextContent(/escalated/));
    expect(line).toHaveTextContent(/CORE-1/);
    expect(line).toHaveAttribute("data-kind", "escalated");
  });

  it("under reduced motion there is no travel, ring, walkway or bar animation", async () => {
    setReducedMotion(true);
    const view = renderRooms([roomWith([{ id: "CORE-1", stage: "build" }])]);
    view.rerender(
      <Rooms
        rooms={[roomWith([{ id: "CORE-1", stage: "review" }])]}
        initialView="stage"
        hidden={new Set()}
        onHide={vi.fn()}
        onShow={vi.fn()}
      />,
    );
    await waitFor(() => expect(stageOf("CORE-1")).toBe("review"));
    const room = screen.getByRole("region", { name: "Room Core" });
    expect(room).toHaveClass("live-stopped");
    const pill = ticketEl("Core", "CORE-1");
    expect(pill).not.toHaveAttribute("data-travel");
    expect(pill).not.toHaveClass("live-travel");
    expect(within(pill).queryByTestId("ticket-ring")).toBeNull();
    expect(within(room).getByTestId("walkway-dashes")).toHaveClass("live-stopped");
    const bar = within(room).queryByTestId("station-bar");
    if (bar) expect(bar).toHaveClass("live-stopped");
  });

  it("when the room is stale (missed polls), everything stops and a move shows no travel", async () => {
    setReducedMotion(false);
    const stale = new Set(["core"]);
    const renderStale = (stage: LiveStage) => (
      <Rooms
        rooms={[roomWith([{ id: "CORE-1", stage }])]}
        initialView="stage"
        hidden={new Set()}
        stale={stale}
        onHide={vi.fn()}
        onShow={vi.fn()}
      />
    );
    const view = render(<Rooms
      rooms={[roomWith([{ id: "CORE-1", stage: "build" }])]}
      initialView="stage"
      hidden={new Set()}
      stale={stale}
      onHide={vi.fn()}
      onShow={vi.fn()}
    />);
    view.rerender(renderStale("review"));
    await waitFor(() => expect(stageOf("CORE-1")).toBe("review"));
    const room = screen.getByRole("region", { name: "Room Core" });
    expect(room).toHaveClass("live-stopped");
    const pill = ticketEl("Core", "CORE-1");
    expect(pill).not.toHaveAttribute("data-travel");
    expect(pill).not.toHaveClass("live-travel");
    expect(within(pill).queryByTestId("ticket-ring")).toBeNull();
    expect(within(room).getByTestId("walkway-dashes")).toHaveClass("live-stopped");
  });

  it("the travel and ring styles take their time from --duration-travel, and the walkway moves", () => {
    const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
    const css = readFileSync(resolve(root, "features/live/live.css"), "utf8");
    expect(css).toMatch(/\.live-travel\s*\{[^}]*animation:\s*liveTravel\s+var\(--duration-travel\)/);
    expect(css).toMatch(/\.live-ring\s*\{[^}]*liveLandRing[^;]*var\(--duration-travel\)/);
    expect(css).toMatch(/@keyframes liveWalkway/);
    expect(css).toMatch(/\.live-walkway\s*\{[^}]*animation:\s*liveWalkway/);
    const reduced = css.slice(css.indexOf("@media (prefers-reduced-motion: reduce)"));
    for (const cls of [".live-travel", ".live-ring", ".live-walkway", ".live-station-bar"]) {
      expect(reduced).toMatch(new RegExp(`${cls.replace(".", "\\.")}\\s*\\{\\s*animation:\\s*none`));
    }
  });
});

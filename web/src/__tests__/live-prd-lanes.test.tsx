// GRPH-3521 (PRD GRPH-P164 "PRDs and maintenance"): PRD and maintenance lanes in a room.
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { PrdLanes } from "@/features/live/PrdLanes";
import { type RoomTicket, prdLanes } from "@/features/live/liveUtils";
import type { LiveRoomProgress, LiveRoomPrd } from "@/lib/types";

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

  it("places tickets in their stage columns and uses the station pill", () => {
    renderLanes([ticket({ id: "CORE-1", prd: "CORE-P1", stage: "review", status: "review" })], [prd("CORE-P1")]);
    const cell = screen.getAllByTestId("lane-stage").find((c) => c.getAttribute("data-stage") === "review")!;
    const pill = within(cell).getByTestId("room-ticket");
    expect(pill).toHaveAttribute("data-ticket", "CORE-1");
    expect(pill).toHaveClass("live-pill");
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

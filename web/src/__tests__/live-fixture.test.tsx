import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { LiveView } from "@/features/live/LiveView";
import { LIVE_FIXTURE_ROOMS, liveFixtureFetch } from "@/features/live/liveFixture";
import { roomTickets, ticketStatusState } from "@/features/live/liveUtils";
import { ProjectProvider } from "@/features/ProjectContext";
import type { AlertsFeed } from "@/lib/types";

/** GRPH-3512 (PRD GRPH-P164 "Design reference"): the fixture fills the real Live page. */

const tickets = LIVE_FIXTURE_ROOMS.rooms.flatMap((r) => roomTickets(r.board, r.unheld));

describe("Live fixture (GRPH-3512)", () => {
  beforeEach(() => {
    vi.stubGlobal("fetch", vi.fn(liveFixtureFetch));
  });
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("renders three rooms with every ticket on the real page", async () => {
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter initialEntries={["/live"]}>
          <ProjectProvider>
            <LiveView />
          </ProjectProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    for (const room of LIVE_FIXTURE_ROOMS.rooms) {
      const el = within(await screen.findByRole("region", { name: `Room ${room.name}` }));
      const drawn = el.getAllByTestId("room-ticket").map((t) => t.getAttribute("data-ticket"));
      expect(drawn.sort()).toEqual(roomTickets(room.board, room.unheld).map((t) => t.id).sort());
    }
    expect(screen.getAllByTestId("live-room")).toHaveLength(3);
    const coreLine = within(screen.getByRole("region", { name: "Room Core Platform" }))
      .getByTestId("room-counts").textContent?.replace(/\s+/g, " ").trim();
    expect(coreLine).toBe("6 in flight · 4 done today · 2 bounces · 1 held back");
    expect(within(screen.getByRole("region", { name: "Room Web Console" }))
      .getByTestId("room-counts")).toHaveTextContent("held back not reported");
    // The alerts the needs-a-person tickets raised.
    await waitFor(() =>
      expect(screen.getAllByTestId("live-alert").some((el) => el.getAttribute("data-project") === "web")).toBe(true),
    );
  });

  it("marks every room whose alert needs a person (GRPH-3639)", async () => {
    const alerts = (await (await liveFixtureFetch("/api/me/alerts")).json()) as AlertsFeed;
    const person = alerts.alerts.filter((a) => a.kind === "response_needed");
    expect(person.length).toBeGreaterThan(0);
    for (const a of person) {
      expect(tickets.find((t) => t.id === a.ticket)?.questionState).toBe("response_needed");
    }

    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter initialEntries={["/live"]}>
          <ProjectProvider>
            <LiveView />
          </ProjectProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    for (const [name, stage] of [["Core Platform", "spec"], ["Web Console", "build"], ["Operations", "build"]]) {
      const room = await screen.findByRole("region", { name: `Room ${name}` });
      expect(room).toHaveAttribute("data-needs-you", "1");
      expect(room.className).toContain("border-st-needs_you");
      expect(within(room).getByTestId("room-needs-you")).toHaveTextContent("1 needs you");
      const cell = room.querySelector(`[data-testid="stage-cell"][data-stage="${stage}"]`);
      expect(cell).toHaveTextContent("1 needs you");
    }
    expect(screen.getAllByTestId("project-chip-needs-you")).toHaveLength(3);
  });

  it("holds one ticket at each stage but Release", () => {
    const stages = new Set(tickets.map((t) => t.stage));
    expect([...stages].sort()).toEqual(["build", "learn", "merge", "plan", "review", "spec"]);
  });

  it("lists no unheld ticket the rooms read would not send (GRPH-3539)", () => {
    const statuses = LIVE_FIXTURE_ROOMS.rooms.flatMap((r) => (r.unheld?.tickets ?? []).map((t) => t.status));
    expect(statuses.length).toBeGreaterThan(0);
    for (const status of statuses) expect(["next", "in_progress", "review", "blocked"]).toContain(status);
  });

  it("holds each special state the PRD section lists", () => {
    const states = tickets.map(ticketStatusState);
    expect(states).toContain("blocked_needs_you");
    expect(states).toContain("blocked_unstick");
    expect(states).toContain("escalated");
    expect(tickets.some((t) => t.bounces === 2)).toBe(true);
    expect(tickets.some((t) => t.stage === "review" && t.builder !== null && t.reviewer === null)).toBe(true);
  });
});

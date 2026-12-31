// GRPH-P144 "Live data read": the stage list is the server's. The frontend names the same seven
// stages in the same order and derives none of them.
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { cleanup, render } from "@testing-library/react";
import { createElement } from "react";
import { afterEach, describe, expect, it } from "vitest";

import { StageStrip, type StageStripProps } from "@/components/kit/StageStrip";
import { PLAIN_BLOCKED, QUESTION_STATE, type RoomTicket, STATUS_STATE, ticketStatusState } from "@/features/live/liveUtils";
import {
  LIVE_STAGES,
  type LiveBoard,
  type LiveRoom,
  type LiveRooms,
  type LiveStage,
  type LiveStageCount,
  type LiveStages,
} from "@/lib/types";

const backend = resolve(dirname(fileURLToPath(import.meta.url)), "../../../backend");

/** The read's stage values: the one enumerated list the API serves, `live_stage.STAGES`.
 *  Throws when the list cannot be read, so a moved or renamed list is a failure and never
 *  an empty list that every check below would pass. */
function serverStages(): string[] {
  const src = readFileSync(resolve(backend, "app/services/live_stage.py"), "utf8");
  const m = src.match(/^STAGES = \(([^)]*)\)/m);
  if (!m) throw new Error("backend live_stage.py no longer declares STAGES = (...)");
  const stages = [...m[1]!.matchAll(/"([^"]+)"/g)].map((x) => x[1]!);
  if (stages.length === 0) throw new Error("backend live_stage.STAGES reads as empty");
  return stages;
}

/** The ticket statuses, `items.STATUSES`. Throws when the list cannot be read. */
function serverStatuses(): string[] {
  const src = readFileSync(resolve(backend, "app/services/items.py"), "utf8");
  const m = src.match(/^STATUSES = \[([^\]]*)\]/m);
  if (!m) throw new Error("backend items.py no longer declares STATUSES = [...]");
  const statuses = [...m[1]!.matchAll(/"([^"]+)"/g)].map((x) => x[1]!);
  if (statuses.length === 0) throw new Error("backend items.STATUSES reads as empty");
  return statuses;
}

/** The question states: every constant `waits._open_decision_state` can return, resolved to its
 *  string, so a new one is read without anyone listing it. Throws when any cannot be read. */
function serverQuestionStates(): string[] {
  const src = readFileSync(resolve(backend, "app/services/waits.py"), "utf8");
  const body = src.match(/^def _open_decision_state\(.*\n((?:(?:[ \t].*)?\n)+)/m)?.[1];
  if (!body) throw new Error("backend waits.py no longer defines _open_decision_state");
  const returned = [...body.matchAll(/^\s*return (.+)$/gm)].flatMap((r) =>
    // In `A if cond else B` only A and B are returned; the condition names no state.
    [...r[1]!.replace(/ if .+? else /, " ").matchAll(/"([^"]+)"|\b([A-Z][A-Z_]+)\b/g)].map((x) => {
      if (x[1]) return x[1];
      const value = src.match(new RegExp(`^${x[2]} = "([^"]+)"`, "m"))?.[1];
      if (!value) throw new Error(`backend waits.py returns ${x[2]} with no string value`);
      return value;
    }),
  );
  if (returned.length === 0) throw new Error("backend question states read as empty");
  return [...new Set(returned)];
}

const ticket = (over: Partial<RoomTicket>) =>
  ({ status: "blocked", blocked: true, escalated: false, questionState: null, ...over }) as RoomTicket;

afterEach(() => cleanup());

describe("Live ticket states", () => {
  it("handles every ticket status the server has", () => {
    const statuses = serverStatuses();
    expect(statuses.filter((s) => !Object.hasOwn(STATUS_STATE, s)), "statuses the page does not handle").toEqual([]);
  });

  it("handles every question state the server can give a ticket", () => {
    const states = serverQuestionStates();
    expect(states.filter((q) => !Object.hasOwn(QUESTION_STATE, q)), "question states the page does not handle").toEqual([]);
    for (const q of states) {
      expect(ticketStatusState(ticket({ questionState: q as RoomTicket["questionState"] }))).not.toBe(PLAIN_BLOCKED);
    }
  });
});

describe("Live stage schema", () => {
  it("matches backend live_stage.STAGES in order", () => {
    expect([...LIVE_STAGES]).toEqual(serverStages());
  });

  // GRPH-2931: the frontend renders the stage the read returns and derives none. So every
  // value the read can return has to have a cell on the Stage Strip to land in.
  it("every stage value the read can return has a Stage Strip cell", () => {
    const server = serverStages();
    // The read's own shape (`stages` on the board and on GET /live/stages), one row per value.
    const read = server.map((stage, i) => ({ stage, agents: i + 1 })) as LiveStageCount[];
    const counts = Object.fromEntries(read.map((r) => [r.stage, r.agents])) as StageStripProps["counts"];
    const { container } = render(createElement(StageStrip, { counts }));
    const cells = new Map(
      [...container.querySelectorAll('[data-testid="stage-cell"]')].map(
        (c) => [c.getAttribute("data-stage"), c.getAttribute("data-count")] as const,
      ),
    );
    expect(server.filter((s) => !cells.has(s)), "stage values with no Stage Strip cell").toEqual([]);
    // The cell shows the number the read gave for that stage, not one worked out here.
    expect(server.map((s) => cells.get(s))).toEqual(read.map((r) => String(r.agents)));
  });

  it("a stage the read returns is one the Stage Strip takes as it is", () => {
    // Compile-time: any `LiveStage` goes into the strip's props with no mapping between, so
    // `tsc` refuses a stage added to the frontend's list that the strip does not draw.
    const asProps = (stage: LiveStage): StageStripProps => ({ counts: {}, active: stage });
    expect(LIVE_STAGES.map((s) => asProps(s).active)).toEqual([...LIVE_STAGES]);
  });

  it("types the board fields the server sends", () => {
    const board = {
      stages: [{ stage: "release", agents: 0 }],
      users: [{ agents: [{ vendor: "undeclared", model: "undeclared",
        holdings: [{ stage: "review", blocked: true, bounces: 2, escalated: false }] }] }],
    } as unknown as LiveBoard;
    const h = board.users[0].agents[0].holdings[0];
    expect(h.stage).toBe("review");
    expect(board.users[0].agents[0].vendor).toBe("undeclared");
    expect(board.stages?.[0].agents).toBe(0);
  });

  it("types the rooms read the server sends (GRPH-2932)", () => {
    const router = readFileSync(resolve(backend, "app/routers/live.py"), "utf8");
    expect(router).toContain('@router.get("/rooms")');
    const svc = readFileSync(resolve(backend, "app/services/live.py"), "utf8");
    const room: Record<keyof LiveRoom, true> = { project_id: true, name: true, direction: true, board: true, unheld: true };
    for (const k of Object.keys(room)) expect(svc).toContain(`"${k}": `);
    const read: Record<keyof LiveRooms, true> = { served_at: true, project_id: true, rooms: true };
    for (const k of Object.keys(read)) expect(svc).toContain(`"${k}": `);
  });

  it("types the stage strip read with the time it was taken (GRPH-2933)", () => {
    const svc = readFileSync(resolve(backend, "app/services/live_stage.py"), "utf8");
    const read: Record<keyof LiveStages, true> = { served_at: true, project_id: true, online_agents: true, stages: true };
    for (const k of Object.keys(read)) expect(svc).toContain(`"${k}": `);
  });
});

// GRPH-P144 "Live data read": the stage list is the server's. The frontend names the same seven
// stages in the same order and derives none of them.
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { describe, expect, it } from "vitest";

import { LIVE_STAGES, type LiveBoard, type LiveRoom, type LiveRooms, type LiveStages } from "@/lib/types";

const backend = resolve(dirname(fileURLToPath(import.meta.url)), "../../../backend");

describe("Live stage schema", () => {
  it("matches backend live_stage.STAGES in order", () => {
    const src = readFileSync(resolve(backend, "app/services/live_stage.py"), "utf8");
    const m = src.match(/^STAGES = \(([^)]*)\)/m);
    expect(m).not.toBeNull();
    const server = [...m![1].matchAll(/"([a-z]+)"/g)].map((x) => x[1]);
    expect([...LIVE_STAGES]).toEqual(server);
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
    const room: Record<keyof LiveRoom, true> = { project_id: true, name: true, direction: true, board: true };
    for (const k of Object.keys(room)) expect(svc).toContain(`"${k}": `);
    const read: Record<keyof LiveRooms, true> = { served_at: true, project_id: true, rooms: true };
    for (const k of Object.keys(read)) expect(svc).toContain(`"${k}": `);
  });

  it("types the stage strip read with the time it was taken (GRPH-2933)", () => {
    const svc = readFileSync(resolve(backend, "app/services/live_stage.py"), "utf8");
    const read: Record<keyof LiveStages, true> = { served_at: true, project_id: true, stages: true };
    for (const k of Object.keys(read)) expect(svc).toContain(`"${k}": `);
  });
});

// GRPH-P144 "Live data read": the stage list is the server's. The frontend names the same seven
// stages in the same order and derives none of them.
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { describe, expect, it } from "vitest";

import { LIVE_STAGES, type LiveBoard } from "@/lib/types";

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
});

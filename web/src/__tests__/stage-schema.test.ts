// GRPH-P144 "Live data read": the stage list is the server's. The frontend names the same seven
// stages in the same order and derives none of them.
import { spawnSync } from "node:child_process";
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

const testDir = dirname(fileURLToPath(import.meta.url));
const backend = resolve(testDir, "../../../backend");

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

/**
 * Ticket statuses from `items.STATUSES`. Single-quoted entries count: a reader that keeps
 * only double quotes reports a short list and the page check passes without them.
 * An entry that is not a string fails the read even when the other entries parsed.
 */
function readStatuses(src: string): string[] {
  const m = src.match(/^STATUSES = \[([^\]]*)\]/m);
  if (!m) throw new Error("backend items.py no longer declares STATUSES = [...]");
  const statuses: string[] = [];
  const unread: string[] = [];
  for (const tok of m[1]!.matchAll(/"([^"\\]*)"|'([^'\\]*)'|#[^\n]*|([^\s,]+)/g)) {
    if (tok[1] !== undefined) statuses.push(tok[1]);
    else if (tok[2] !== undefined) statuses.push(tok[2]);
    else if (tok[3] !== undefined) unread.push(tok[3]);
  }
  if (unread.length > 0) {
    throw new Error(`cannot read an entry in backend items.STATUSES: ${unread.join(", ")}`);
  }
  if (statuses.length === 0) throw new Error("backend items.STATUSES reads as empty");
  return statuses;
}

function serverStatuses(): string[] {
  return readStatuses(readFileSync(resolve(backend, "app/services/items.py"), "utf8"));
}

// Python's AST preserves annotated assignments and inline branches that line-based scans miss.
function readQuestionStates(src: string): string[] {
  const reader = resolve(testDir, "question_states.py");
  const result = spawnSync("python3", ["-I", reader], { input: src, encoding: "utf8" });
  if (result.error) throw result.error;
  if (result.status !== 0) throw new Error(result.stderr.trim());
  return JSON.parse(result.stdout);
}

function serverQuestionStates(): string[] {
  return readQuestionStates(readFileSync(resolve(backend, "app/services/waits.py"), "utf8"));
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

/** A stand-in for `waits.py`: the constants, then the functions the read walks. */
function decisionSource(body: string, depsBody = "    return None"): string {
  return [
    'CHECKING = "checking"',
    'RESPONSE_NEEDED = "response_needed"',
    "def _open_decision_state(wait: Item) -> str | None:",
    body,
    "def _state_with_deps(item, deps):",
    depsBody,
    "def question_state(db, item):",
    "    own = _open_decision_state(item)",
    "    return own",
    "def question_states(db, items):",
    "    states = {}",
    "    for iid in items:",
    "        states[iid] = _state_with_deps(iid, [])",
    "    return states",
    "",
  ].join("\n");
}

describe("reading statuses and question states", () => {
  it("reads a single-quoted status along with the double-quoted ones", () => {
    expect(readStatuses(`STATUSES = ["backlog", "next", 'paused']\n`)).toEqual(["backlog", "next", "paused"]);
  });

  it("rejects an entry it cannot read even when other statuses parsed", () => {
    expect(() => readStatuses(`STATUSES = ["backlog", "next", paused]\n`)).toThrow(/cannot read/);
  });

  it("reads a question state assigned to a name and then returned", () => {
    const src = decisionSource(
      [
        '    state = "deferred"',
        "    return state",
        '    return RESPONSE_NEEDED if d.get("needs_person_at") else CHECKING',
      ].join("\n"),
    );
    expect(readQuestionStates(src).sort()).toEqual(["checking", "deferred", "response_needed"]);
  });

  it.each([
    ["ordinary", '    if d.get("deferred"):\n        state = "deferred"'],
    ["annotated", '    if d.get("deferred"):\n        state: str = "deferred"'],
    ["inline", '    if d.get("deferred"): state = "deferred"'],
  ])("reads both branches with an %s assignment to a returned name", (_, branch) => {
    const src = decisionSource(
      [
        '    if d.get("needs_person_at"):',
        "        return RESPONSE_NEEDED",
        branch,
        "    else:",
        "        state = CHECKING",
        "    return state",
      ].join("\n"),
    );
    expect(readQuestionStates(src).sort()).toEqual(["checking", "deferred", "response_needed"]);
  });

  it("reads an inline return alongside the other states", () => {
    const src = decisionSource('    if pending: return "deferred"\n    return CHECKING');
    expect(readQuestionStates(src).sort()).toEqual(["checking", "deferred"]);
  });

  it("reads a conditional module binding of a returned constant", () => {
    const src = decisionSource("    return CHECKING").replace(
      'CHECKING = "checking"',
      'CHECKING = "checking"\nif pending:\n    CHECKING = "deferred"',
    );
    expect(readQuestionStates(src)).toEqual(["checking", "deferred"]);
  });

  it("reports the line of an unreadable module binding of a returned constant", () => {
    const src = decisionSource("    return CHECKING").replace(
      'CHECKING = "checking"',
      'CHECKING = "checking"\nif pending:\n    CHECKING, other = "deferred", 1',
    );
    expect(() => readQuestionStates(src)).toThrow(/cannot read.*line 3:/);
  });

  it.each([
    'warmed[item.id] = "deferred"',
    'warmed.update({item.id: "deferred"})',
    "alias = warmed",
    'warmed = {item.id: "deferred"}',
  ])("rejects an unsafe cached return after %s", (change) => {
    const src = decisionSource("    return CHECKING").replace(
      "    own = _open_decision_state(item)",
      [
        "    warmed = db.info.get(_PRECOMPUTED_STATES)",
        "    if warmed is not None and item.id in warmed:",
        `        ${change}`,
        "        return warmed[item.id]",
        "    own = _open_decision_state(item)",
      ].join("\n"),
    );
    expect(() => readQuestionStates(src)).toThrow(/cannot read.*line 10:/);
  });

  it.each([
    ["tuple", '    state, y = "deferred", 1'],
    ["match", '    match d:\n        case {"s": state}: pass'],
  ])("rejects a %s binding of an otherwise readable return name", (_, binding) => {
    const src = decisionSource(["    state = CHECKING", binding, "    return state"].join("\n"));
    expect(() => readQuestionStates(src)).toThrow(/cannot read.*line \d+/);
  });

  it("reads a question state written only to the batch map used by Live", () => {
    const src = decisionSource("    return CHECKING").replace(
      "states[iid] = _state_with_deps(iid, [])",
      'states[iid] = "deferred"',
    );
    expect(readQuestionStates(src).sort()).toEqual(["checking", "deferred"]);
  });

  it("rejects an unrecognized batch mutation alongside a readable write", () => {
    const src = decisionSource("    return CHECKING").replace(
      "    return states",
      '    states.update({iid: "deferred"})\n    return states',
    );
    expect(() => readQuestionStates(src)).toThrow(/cannot read.*line \d+/);
  });

  it("rejects an unreadable assignment even when another branch assigns a known state", () => {
    const src = decisionSource(
      [
        "    if pending:",
        "        state: str = UNKNOWN",
        "    else:",
        "        state = CHECKING",
        "    return state",
      ].join("\n"),
    );
    expect(() => readQuestionStates(src)).toThrow(/cannot read/);
  });

  it("rejects a return it cannot read even when another return parsed", () => {
    const src = decisionSource(
      [
        '    return RESPONSE_NEEDED if d.get("needs_person_at") else CHECKING',
        "    return state",
      ].join("\n"),
    );
    expect(() => readQuestionStates(src)).toThrow(/cannot read/);
  });

  it("does not treat a string in a return condition as a question state", () => {
    const src = decisionSource(
      '    return RESPONSE_NEEDED if d.get("needs_person_at") else CHECKING',
    );
    expect(readQuestionStates(src).sort()).toEqual(["checking", "response_needed"]);
  });

  it("reads a question state returned only on the dependency path", () => {
    const src = decisionSource(
      '    return RESPONSE_NEEDED if d.get("needs_person_at") else CHECKING',
      [
        "    own = _open_decision_state(item)",
        "    if own is not None:",
        "        return own",
        '    return "deferred"',
      ].join("\n"),
    );
    expect(readQuestionStates(src).sort()).toEqual(["checking", "deferred", "response_needed"]);
  });

  it("rejects an unreadable dependency return even when other states parsed", () => {
    const src = decisionSource(
      '    return RESPONSE_NEEDED if d.get("needs_person_at") else CHECKING',
      ["    own = _open_decision_state(item)", "    return own", "    return state"].join("\n"),
    );
    expect(() => readQuestionStates(src)).toThrow(/cannot read/);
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
    const room: Record<keyof LiveRoom, true> = { project_id: true, name: true, direction: true, board: true, unheld: true, prds: true, maintenance: true };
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

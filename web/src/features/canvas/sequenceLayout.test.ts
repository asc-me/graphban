import { describe, expect, it } from "vitest";

import { readSequenceDiagram, visibleSequence, type SequenceShow } from "@/lib/canvas";

import { layoutSequence, wrapSequenceText, SEQUENCE_CHAR_W, type SequenceLayout } from "./sequenceLayout";

const FLOW = [
  "sequenceDiagram",
  "  autonumber",
  "  participant B as Browser",
  "  participant API as Graphban API",
  "  participant IDP as Identity provider (OIDC)",
  "  participant DB as Database",
  '  %% section "Start sign in"',
  "  B->>API: GET /auth/login",
  "  API-->>B: 302 to the identity provider with state and nonce",
  "  B->>IDP: GET /authorize<br/>client_id, state, nonce",
  "  API->>API: Check the state against the cookie",
  "  B->>DB: A message that crosses three gaps and is long enough to need them",
  '  %% section "Callback"',
  "  alt code valid",
  "    API->>IDP: POST /token",
  "    loop until the row is written",
  "      API->>DB: upsert",
  "    end",
  "  else code expired",
  "    API-->>B: 401 sign in again",
  "  end",
  "  DB->>DB: vacuum the sessions table, see @item:GRPH-77",
  "  Note over API,IDP: Both sides keep the nonce",
].join("\n");

function lay(show: SequenceShow = { kind: "all" }, closed: string[] = []): SequenceLayout {
  const diagram = readSequenceDiagram(FLOW)!;
  return layoutSequence(diagram, visibleSequence(diagram, show), new Set(closed));
}

function lineText(line: { runs: { text: string }[] }): string {
  return line.runs.map((run) => run.text).join("");
}

describe("GRPH-3254 sequence layout: columns are sized from names and messages", () => {
  it("gives every participant a box its name fits, with no two boxes overlapping", () => {
    const layout = lay();
    const heads = layout.participants;
    for (let i = 0; i + 1 < heads.length; i++) {
      expect(heads[i].x + heads[i].w / 2).toBeLessThan(heads[i + 1].x - heads[i + 1].w / 2);
    }
    for (const head of heads) {
      expect(head.lines.join(" ")).toBe(head.label);
      for (const line of head.lines) expect(line.length * SEQUENCE_CHAR_W).toBeLessThanOrEqual(head.w - 16);
      expect(head.x - head.w / 2).toBeGreaterThanOrEqual(0);
      expect(head.x + head.w / 2).toBeLessThanOrEqual(layout.width);
    }
    expect(heads.find((head) => head.id === "IDP")!.lines).toEqual(["Identity provider", "(OIDC)"]);
  });

  it("fits every label between the lifelines its arrow joins, and a self message before the next lifeline", () => {
    const layout = lay();
    const xs = layout.participants.map((p) => p.x);
    const messages = layout.sections.flatMap((section) => section.messages);
    expect(messages).toHaveLength(9);
    for (const laid of messages) {
      const longest = Math.max(...laid.label.lines.map((line) => line.chars));
      expect(laid.label.w).toBeGreaterThanOrEqual(longest * SEQUENCE_CHAR_W);
      if (laid.self) {
        const next = xs.find((x) => x > laid.x1) ?? layout.width;
        expect(laid.label.x).toBeGreaterThan(laid.x1);
        expect(laid.label.x + laid.label.w).toBeLessThan(next);
        continue;
      }
      const lo = Math.min(laid.x1, laid.x2);
      const hi = Math.max(laid.x1, laid.x2);
      expect(laid.label.x - laid.label.w / 2).toBeGreaterThan(lo);
      expect(laid.label.x + laid.label.w / 2).toBeLessThan(hi);
    }
  });

  it("wraps a long message and keeps <br/> as a line break", () => {
    const layout = lay();
    const messages = layout.sections.flatMap((section) => section.messages);
    expect(messages[1].label.lines.map(lineText)).toEqual(["2. 302 to the identity provider", "with state and nonce"]);
    expect(messages[2].label.lines.map(lineText)).toEqual(["3. GET /authorize", "client_id, state, nonce"]);
    // A taller label makes a taller row: the next row starts below it.
    expect(messages[2].y).toBeGreaterThanOrEqual(messages[1].y + messages[1].h);
    expect(messages[1].h).toBeGreaterThan(messages[0].h);
  });

  it("keeps the lifelines where they are when a section is folded or a path is chosen", () => {
    const all = lay();
    const folded = lay({ kind: "all" }, ["s0", "b0"]);
    const working = lay({ kind: "working" });
    const xs = (layout: SequenceLayout): number[] => layout.participants.map((p) => p.x);
    expect(xs(folded)).toEqual(xs(all));
    expect(xs(working)).toEqual(xs(all));
    expect(folded.width).toBe(all.width);
    expect(folded.height).toBeLessThan(all.height);
  });

  it("numbers the whole diagram once, then folds and filters", () => {
    const numbers = (layout: SequenceLayout): (number | null)[] =>
      layout.sections.flatMap((section) => section.messages).map((laid) => laid.number);
    expect(numbers(lay())).toEqual([1, 2, 3, 4, 5, 6, 7, 8, 9]);
    expect(numbers(lay({ kind: "all" }, ["s0"]))).toEqual([6, 7, 8, 9]);
    expect(numbers(lay({ kind: "working" }))).toEqual([1, 2, 3, 4, 5, 6, 7, 9]);
    expect(numbers(lay({ kind: "all" }, ["b1"]))).toEqual([1, 2, 3, 4, 5, 6, 8, 9]);
  });

  it("closing a section keeps its header and lays out none of its steps", () => {
    const layout = lay({ kind: "all" }, ["s0"]);
    const [first, second] = layout.sections;
    expect(first.closed).toBe(true);
    expect(first.header).not.toBeNull();
    expect(first.messages).toHaveLength(0);
    expect(first.steps).toBe(5);
    expect(second.header!.y).toBeGreaterThanOrEqual(first.header!.y + first.header!.h);
    expect(second.messages.length).toBeGreaterThan(0);
  });

  it("insets a nested block by its depth and closes a block down to its header", () => {
    const open = lay();
    const [outer, inner] = open.sections[1].blocks;
    expect([outer.id, inner.id, outer.depth, inner.depth]).toEqual(["b0", "b1", 0, 1]);
    expect(inner.x).toBeGreaterThan(outer.x);
    expect(inner.x + inner.w).toBeLessThan(outer.x + outer.w);
    expect(inner.y).toBeGreaterThan(outer.y);
    expect(inner.y + inner.h).toBeLessThan(outer.y + outer.h);
    // The innermost border still clears the outermost lifelines.
    expect(inner.x).toBeLessThan(open.participants[0].x);
    expect(inner.x + inner.w).toBeGreaterThan(open.participants[open.participants.length - 1].x);
    expect(outer.branches.map((branch) => branch.label)).toEqual(["else code expired"]);

    const shut = lay({ kind: "all" }, ["b0"]).sections[1].blocks;
    expect(shut).toHaveLength(1);
    expect(shut[0].closed).toBe(true);
    expect(shut[0].h).toBe(shut[0].headerH);
    expect(shut[0].steps).toBe(3);
  });

  it("names a block filtered to one failure by that failure, and places a note over its participants", () => {
    const diagram = readSequenceDiagram(FLOW)!;
    const layout = layoutSequence(diagram, visibleSequence(diagram, { kind: "failure", id: "b0:1" }), new Set());
    expect(layout.sections[1].blocks.map((block) => block.label)).toEqual(["else code expired"]);
    const note = lay().sections[1].notes[0];
    const api = lay().participants[1].x;
    const idp = lay().participants[2].x;
    expect(note.x).toBeLessThanOrEqual(api);
    expect(note.x + note.w).toBeGreaterThanOrEqual(idp);
  });

  it("lays the same text out the same way twice", () => {
    expect(lay()).toEqual(lay());
  });
});

describe("GRPH-3254 wrapSequenceText", () => {
  it("never splits a citation, and marks an unresolved one", () => {
    const lines = wrapSequenceText("see @item:GRPH-77 for the reason (and @prd:GRPH-P157).", 12, {
      "@item:GRPH-77": { resolved: false, reason: "missing item" },
      "@prd:GRPH-P157": { resolved: true },
    });
    const runs = lines.flatMap((line) => line.runs);
    const cites = runs.filter((run) => run.kind === "citation");
    expect(cites.map((run) => [run.text, run.citation!.state, run.citation!.reason])).toEqual([
      ["@item:GRPH-77", "unresolved", "missing item"],
      ["@prd:GRPH-P157", "resolved", null],
    ]);
    expect(runs.filter((run) => run.kind === "mark").map((run) => run.text.trim()).join(" ")).toBe(
      "— unresolved: missing item",
    );
    // Punctuation glued to a citation stays on its line.
    expect(lines.map(lineText).some((line) => line.includes("(and") || line.includes("@prd:GRPH-P157)."))).toBe(true);
    expect(lines.map(lineText).join(" ")).toBe("see @item:GRPH-77 — unresolved: missing item for the reason (and @prd:GRPH-P157).");
    for (const line of lines) expect(line.chars).toBe(lineText(line).length);
  });

  it("does not count the step number against the line", () => {
    const withNumber = wrapSequenceText("one two three four five six", 7, undefined, "12. ");
    const without = wrapSequenceText("one two three four five six", 7);
    expect(without.map(lineText)).toEqual(["one two", "three", "four", "five", "six"]);
    expect(withNumber.map(lineText)).toEqual(["12. one two", "three", "four", "five", "six"]);
    expect(withNumber[0].chars).toBe(11);
  });
});

describe("GRPH-3254 sequence layout holds for generated diagrams", () => {
  function generated(seed: number): string {
    let state = seed * 2654435761 + 1;
    const next = (n: number): number => {
      state = (Math.imul(state, 1664525) + 1013904223) >>> 0;
      return state % n;
    };
    const words = ["GET", "/api/items", "token", "the", "session", "identity", "provider", "with", "a", "nonce", "retry", "@item:GRPH-5"];
    const phrase = (n: number): string => Array.from({ length: n }, () => words[next(words.length)]).join(" ");
    const count = 2 + next(5);
    const ids = Array.from({ length: count }, (_, i) => `P${i}`);
    const lines = ["sequenceDiagram"];
    if (next(2)) lines.push("  autonumber");
    for (const id of ids) lines.push(`  participant ${id} as ${phrase(1 + next(4))}`);
    const steps = (depth: number): void => {
      const n = 1 + next(4);
      for (let i = 0; i < n; i++) {
        const roll = next(10);
        if (roll < 6) {
          lines.push(`  ${ids[next(count)]}->>${ids[next(count)]}: ${phrase(1 + next(9))}${next(4) ? "" : "<br/>second line"}`);
        } else if (roll < 7) {
          lines.push(`  Note over ${ids[next(count)]}: ${phrase(1 + next(8))}`);
        } else if (depth < 3) {
          const kind = ["alt", "opt", "loop"][next(3)];
          lines.push(`  ${kind} ${phrase(1 + next(6))}`);
          steps(depth + 1);
          if (kind === "alt" && next(2)) {
            lines.push(`  else ${phrase(1 + next(5))}`);
            steps(depth + 1);
          }
          lines.push("  end");
        }
      }
    };
    const sections = 1 + next(3);
    for (let s = 0; s < sections; s++) {
      if (sections > 1) lines.push(`  %% section "${phrase(1 + next(5))}"`);
      steps(0);
    }
    return lines.join("\n");
  }

  it("never overlaps two names, never lets a label leave its arrow, and never stacks two rows", () => {
    for (let seed = 1; seed <= 80; seed++) {
      const text = generated(seed);
      const diagram = readSequenceDiagram(text);
      expect(diagram, text).not.toBeNull();
      const layout = layoutSequence(diagram!, visibleSequence(diagram!, { kind: "all" }), new Set());
      const heads = layout.participants;
      for (let i = 0; i + 1 < heads.length; i++) {
        expect(heads[i].x + heads[i].w / 2, text).toBeLessThan(heads[i + 1].x - heads[i + 1].w / 2);
      }
      for (const head of heads) {
        for (const line of head.lines) expect(line.length * SEQUENCE_CHAR_W, text).toBeLessThanOrEqual(head.w - 16);
        expect(head.x - head.w / 2, text).toBeGreaterThanOrEqual(0);
        expect(head.x + head.w / 2, text).toBeLessThanOrEqual(layout.width);
      }
      const xs = heads.map((head) => head.x);
      for (const section of layout.sections) {
        for (const laid of section.messages) {
          if (laid.self) {
            const after = xs.find((x) => x > laid.x1) ?? layout.width;
            expect(laid.label.x + laid.label.w, text).toBeLessThan(after);
          } else {
            expect(laid.label.x - laid.label.w / 2, text).toBeGreaterThan(Math.min(laid.x1, laid.x2));
            expect(laid.label.x + laid.label.w / 2, text).toBeLessThan(Math.max(laid.x1, laid.x2));
          }
        }
        for (const note of section.notes) {
          expect(note.x, text).toBeGreaterThanOrEqual(0);
          expect(note.x + note.w, text).toBeLessThanOrEqual(layout.width);
          const longest = Math.max(...note.lines.map((line) => line.chars), 0);
          expect(longest * SEQUENCE_CHAR_W, text).toBeLessThanOrEqual(note.w - 16);
        }
        const rows = [...section.messages, ...section.notes].sort((a, b) => a.y - b.y);
        for (let i = 0; i + 1 < rows.length; i++) {
          expect(rows[i].y + rows[i].h, text).toBeLessThanOrEqual(rows[i + 1].y);
        }
        for (const block of section.blocks) {
          expect(block.x, text).toBeGreaterThanOrEqual(0);
          expect(block.x + block.w, text).toBeLessThanOrEqual(layout.width);
          expect((block.label.length + 4) * SEQUENCE_CHAR_W, text).toBeLessThanOrEqual(block.w);
          if (xs.length) {
            expect(block.x, text).toBeLessThan(xs[0]);
            expect(block.x + block.w, text).toBeGreaterThan(xs[xs.length - 1]);
          }
        }
        for (const outer of section.blocks) {
          for (const inner of section.blocks) {
            if (inner.depth !== outer.depth + 1) continue;
            if (inner.y < outer.y || inner.y > outer.y + outer.h) continue;
            expect(inner.x, text).toBeGreaterThan(outer.x);
            expect(inner.x + inner.w, text).toBeLessThan(outer.x + outer.w);
            expect(inner.y + inner.h, text).toBeLessThan(outer.y + outer.h);
          }
        }
      }
      expect(layout.height, text).toBeGreaterThan(layout.lifelineBottom);
    }
  });
});

import { describe, expect, it } from "vitest";

import {
  readSequenceDiagram,
  sequenceFailures,
  sequenceNumbers,
  sequenceUnreadableReason,
  visibleSequence,
  type SequenceItem,
  type VisibleSequence,
} from "@/lib/canvas";

const AUTH = [
  "sequenceDiagram",
  "  participant B as Browser",
  "  participant API",
  '  %% section "Sign in"',
  "  B->>API: POST /login",
  "  alt credentials valid",
  "    API-->>B: 200 session",
  "    loop refresh",
  "      B->>API: POST /refresh",
  "      API-->>B: 200 new token",
  "    end",
  "  else wrong password",
  "    API-->>B: 401 invalid",
  "  else rate limited",
  "    API-->>B: 429 slow down",
  "  end",
  '  %% section "After sign in"',
  "  B->>API: GET /dashboard",
  "  API-->>B: 200 dashboard",
].join("\n");

function texts(visible: VisibleSequence): string[] {
  const out: string[] = [];
  const walk = (items: SequenceItem[]) => {
    for (const item of items) {
      if (item.kind === "message" || item.kind === "note") out.push(item.text);
      else for (const branch of item.branches) walk(branch.items);
    }
  };
  for (const section of visible.sections) walk(section.items);
  return out;
}

describe("GRPH-3254 read a sequence diagram", () => {
  it("reads participants, messages, notes and named sections", () => {
    const diagram = readSequenceDiagram(
      [
        "sequenceDiagram",
        "  actor U as Person",
        "  participant API",
        '  %% section "Ask"',
        "  U->>API: POST /login",
        "  Note over API: Checks the password",
        "  API-->>U: 200 session",
      ].join("\n"),
    )!;
    expect(diagram.participants).toEqual([
      { id: "U", label: "Person", actor: true },
      { id: "API", label: "API", actor: false },
    ]);
    expect(diagram.sections.map((s) => s.name)).toEqual(["Ask"]);
    expect(diagram.sections[0].items).toEqual([
      { kind: "message", from: "U", to: "API", arrow: "->>", text: "POST /login" },
      { kind: "note", place: "over API", text: "Checks the password" },
      { kind: "message", from: "API", to: "U", arrow: "-->>", text: "200 session" },
    ]);
  });

  it("reads alt, opt and loop blocks, with a branch per else", () => {
    const diagram = readSequenceDiagram(AUTH)!;
    const alt = diagram.sections[0].items[1];
    expect(alt.kind).toBe("block");
    if (alt.kind !== "block") return;
    expect(alt.blockKind).toBe("alt");
    expect(alt.branches.map((b) => b.label)).toEqual([
      "credentials valid",
      "wrong password",
      "rate limited",
    ]);
    const loop = alt.branches[0].items[1];
    expect(loop.kind).toBe("block");
    if (loop.kind !== "block") return;
    expect(loop.blockKind).toBe("loop");
    expect(loop.branches).toHaveLength(1);
  });

  it("names each else branch as a failure, and qualifies a repeated name", () => {
    const diagram = readSequenceDiagram(AUTH)!;
    const failures = sequenceFailures(diagram);
    expect(failures.map((f) => f.name)).toEqual(["wrong password", "rate limited"]);
    expect(failures.map((f) => f.id)).toEqual(["b0:1", "b0:2"]);
    const repeated = readSequenceDiagram(
      [
        "sequenceDiagram",
        "  A->>B: one",
        "  alt first",
        "    B-->>A: ok",
        "  else denied",
        "    B-->>A: no",
        "  end",
        "  alt second",
        "    B-->>A: ok",
        "  else denied",
        "    B-->>A: no",
        "  end",
      ].join("\n"),
    )!;
    expect(sequenceFailures(repeated).map((f) => f.name)).toEqual([
      "first — denied",
      "second — denied",
    ]);
    const unnamed = readSequenceDiagram(
      ["sequenceDiagram", "  alt check", "    A->>B: ok", "  else", "    A->>B: no", "  end"].join("\n"),
    )!;
    expect(sequenceFailures(unnamed).map((f) => f.name)).toEqual(["else 1"]);
  });

  it("is null for a non-sequence, with no reason", () => {
    expect(readSequenceDiagram("flowchart LR\n  a --> b")).toBeNull();
    expect(sequenceUnreadableReason("flowchart LR\n  a --> b")).toBeNull();
    expect(readSequenceDiagram("")).toBeNull();
  });

  it("says why a sequence it cannot read stays on Mermaid", () => {
    const par = ["sequenceDiagram", "  A->>B: hi", "  par both", "    A->>B: one", "  end"].join("\n");
    expect(readSequenceDiagram(par)).toBeNull();
    expect(sequenceUnreadableReason(par)).toBe(
      "the canvas does not read par blocks in a sequenceDiagram yet",
    );
    const unclosed = ["sequenceDiagram", "  loop forever", "    A->>B: again"].join("\n");
    expect(sequenceUnreadableReason(unclosed)).toBe("a block is not closed with end");
    const stray = ["sequenceDiagram", "  A->>B: hi", "  end"].join("\n");
    expect(sequenceUnreadableReason(stray)).toBe("line 3 closes a block that was never opened");
    const strayElse = ["sequenceDiagram", "  else nope"].join("\n");
    expect(sequenceUnreadableReason(strayElse)).toBe("line 2: else outside an alt block");
    const unknown = ["sequenceDiagram", "  A->>B: hi", "  magic off"].join("\n");
    expect(sequenceUnreadableReason(unknown)).toBe("the canvas cannot read line 3: magic off");
    expect(sequenceUnreadableReason(AUTH)).toBeNull();
    const unquoted = ["sequenceDiagram", "  A->>B: hi", "  %% section Sign in"].join("\n");
    expect(readSequenceDiagram(unquoted)).toBeNull();
    expect(sequenceUnreadableReason(unquoted)).toBe(
      "line 3: could not read the line: %% section Sign in",
    );
    const nested = [
      "sequenceDiagram",
      "  alt ok",
      '    %% section "Inside"',
      "    A->>B: hi",
      "  end",
    ].join("\n");
    expect(sequenceUnreadableReason(nested)).toBe("line 3: a %% section line sits inside a block");
  });

  it("decodes breaks and entity codes, and reads title and autonumber", () => {
    const diagram = readSequenceDiagram(
      [
        "sequenceDiagram",
        "  title Sign in",
        "  autonumber 10 5",
        "  A->>B: hello<br/>#35;1",
      ].join("\n"),
    )!;
    expect(diagram.title).toBe("Sign in");
    expect(diagram.autonumber).toEqual({ start: 10, step: 5 });
    const message = diagram.sections[0].items[0];
    expect(message.kind).toBe("message");
    if (message.kind !== "message") return;
    expect(message.text).toBe("hello\n#1");
  });

  it("gives distinct names when two alts share a label and an else label", () => {
    const diagram = readSequenceDiagram(
      [
        "sequenceDiagram",
        "  A->>B: one",
        "  alt a",
        "    B-->>A: ok",
        "  else no",
        "    B-->>A: denied",
        "  end",
        "  alt a",
        "    B-->>A: ok",
        "  else no",
        "    B-->>A: denied",
        "  end",
      ].join("\n"),
    )!;
    const names = sequenceFailures(diagram).map((f) => f.name);
    expect(names).toHaveLength(2);
    expect(names[0]).not.toBe(names[1]);
  });

  it("blanks front matter and keeps line numbers", () => {
    const source = ["---", "config: true", "---", "sequenceDiagram", "  A->>B: hi", "  magic off"].join("\n");
    expect(sequenceUnreadableReason(source)).toBe("the canvas cannot read line 6: magic off");
  });
});

describe("GRPH-3254 acceptance: Show picks one path", () => {
  it("a failure hides the other failures and every step after the request stops; everything working keeps loops and hides failures", () => {
    const diagram = readSequenceDiagram(AUTH)!;
    const failure = sequenceFailures(diagram)[0];

    const chosen = visibleSequence(diagram, { kind: "failure", id: failure.id });
    expect(texts(chosen)).toEqual(["POST /login", "401 invalid"]);
    expect(chosen.stops).toBe(true);
    // The other failure, the working branch, and everything after the stop are gone.
    expect(texts(chosen)).not.toContain("429 slow down");
    expect(texts(chosen)).not.toContain("200 session");
    expect(texts(chosen)).not.toContain("GET /dashboard");
    expect(chosen.sections.map((s) => s.name)).toEqual(["Sign in"]);

    const working = visibleSequence(diagram, { kind: "working" });
    expect(texts(working)).toEqual([
      "POST /login",
      "200 session",
      "POST /refresh",
      "200 new token",
      "GET /dashboard",
      "200 dashboard",
    ]);
    expect(working.stops).toBe(false);
    expect(texts(working)).not.toContain("401 invalid");
    expect(texts(working)).not.toContain("429 slow down");

    const every = visibleSequence(diagram, { kind: "all" });
    expect(texts(every)).toContain("401 invalid");
    expect(texts(every)).toContain("429 slow down");
    expect(texts(every)).toContain("POST /refresh");
    expect(every.stops).toBe(false);
  });

  it("keeps an opt on the working path", () => {
    const diagram = readSequenceDiagram(
      [
        "sequenceDiagram",
        "  A->>B: ask",
        "  opt remember me",
        "    A->>B: set cookie",
        "  end",
        "  alt ok",
        "    B-->>A: yes",
        "  else no",
        "    B-->>A: denied",
        "  end",
      ].join("\n"),
    )!;
    expect(texts(visibleSequence(diagram, { kind: "working" }))).toEqual([
      "ask",
      "set cookie",
      "yes",
    ]);
  });

  it("reaches a failure inside a loop through the loop, and stops there", () => {
    const diagram = readSequenceDiagram(
      [
        "sequenceDiagram",
        "  A->>B: start",
        "  loop retries",
        "    A->>B: try",
        "    alt ok",
        "      B-->>A: done",
        "    else timeout",
        "      B-->>A: timed out",
        "    end",
        "  end",
        "  A->>B: after",
      ].join("\n"),
    )!;
    const failure = sequenceFailures(diagram).find((f) => f.name === "timeout")!;
    const chosen = visibleSequence(diagram, { kind: "failure", id: failure.id });
    expect(texts(chosen)).toEqual(["start", "try", "timed out"]);
    expect(chosen.stops).toBe(true);
    const loop = chosen.sections[0].items[1];
    expect(loop.kind).toBe("block");
    if (loop.kind !== "block") return;
    expect(loop.blockKind).toBe("loop");
  });

  it("keeps the ancestor failure branch that leads to a nested failure, and hides its siblings", () => {
    const diagram = readSequenceDiagram(
      [
        "sequenceDiagram",
        "  A->>B: start",
        "  alt outer ok",
        "    B-->>A: fine",
        "  else outer broken",
        "    A->>B: retry",
        "    alt inner ok",
        "      B-->>A: recovered",
        "    else inner broken",
        "      B-->>A: gave up",
        "    end",
        "  end",
        "  A->>B: after",
      ].join("\n"),
    )!;
    const failure = sequenceFailures(diagram).find((f) => f.name === "inner broken")!;
    const chosen = visibleSequence(diagram, { kind: "failure", id: failure.id });
    expect(texts(chosen)).toEqual(["start", "retry", "gave up"]);
    expect(chosen.stops).toBe(true);
  });

  it("takes the working branch of an alt the failure does not sit in", () => {
    const diagram = readSequenceDiagram(
      [
        "sequenceDiagram",
        "  alt warm",
        "    A->>B: cached",
        "  else cold",
        "    A->>B: fetched",
        "  end",
        "  alt ok",
        "    B-->>A: yes",
        "  else denied",
        "    B-->>A: no",
        "  end",
      ].join("\n"),
    )!;
    const failure = sequenceFailures(diagram).find((f) => f.name === "denied")!;
    expect(texts(visibleSequence(diagram, { kind: "failure", id: failure.id }))).toEqual([
      "cached",
      "no",
    ]);
  });

  it("keeps the same failure ids for the same text", () => {
    const first = sequenceFailures(readSequenceDiagram(AUTH)!);
    const second = sequenceFailures(readSequenceDiagram(AUTH)!);
    expect(first).toEqual(second);
  });
});

describe("GRPH-3254 sequenceNumbers: the whole diagram is numbered once", () => {
  const TEXT = [
    "sequenceDiagram",
    "  autonumber 10 5",
    "  A->>B: one",
    "  alt ok",
    "    B-->>A: two",
    "  else no",
    "    B-->>A: three",
    "  end",
    "  Note over A: not a step",
    "  A->>B: four",
  ].join("\n");

  it("numbers every message in the order the text writes it, from the start and by the step", () => {
    const diagram = readSequenceDiagram(TEXT)!;
    const numbers = sequenceNumbers(diagram);
    expect([...numbers.entries()].map(([message, n]) => `${n} ${message.text}`)).toEqual([
      "10 one",
      "15 two",
      "20 three",
      "25 four",
    ]);
  });

  it("keeps a message's number after visibleSequence filters the diagram", () => {
    const diagram = readSequenceDiagram(TEXT)!;
    const numbers = sequenceNumbers(diagram);
    const shown: string[] = [];
    const walk = (items: SequenceItem[]): void => {
      for (const item of items) {
        if (item.kind === "message") shown.push(`${numbers.get(item)} ${item.text}`);
        else if (item.kind === "block") item.branches.forEach((branch) => walk(branch.items));
      }
    };
    visibleSequence(diagram, { kind: "working" }).sections.forEach((section) => walk(section.items));
    expect(shown).toEqual(["10 one", "15 two", "25 four"]);
    shown.length = 0;
    visibleSequence(diagram, { kind: "failure", id: "b0:1" }).sections.forEach((section) => walk(section.items));
    expect(shown).toEqual(["10 one", "20 three"]);
  });

  it("is empty without autonumber", () => {
    expect(sequenceNumbers(readSequenceDiagram("sequenceDiagram\n  A->>B: hi")!).size).toBe(0);
  });
});

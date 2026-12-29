import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { SequenceReader } from "@/features/canvas/SequenceReader";
import { readSequenceDiagram } from "@/lib/canvas";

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

afterEach(() => cleanup());

function messageTexts(): string[] {
  return [...screen.getByTestId("sequence-reader").querySelectorAll("[data-testid='sequence-message']")].map(
    (el) => el.textContent ?? "",
  );
}

function choose(value: string): void {
  fireEvent.change(screen.getByLabelText("Show"), { target: { value } });
}

describe("GRPH-3254 acceptance: Show picks one path", () => {
  it("a failure hides the other failures and every step after the request stops; everything working keeps loops and hides failures", () => {
    render(<SequenceReader diagram={readSequenceDiagram(AUTH)!} />);
    const select = screen.getByLabelText("Show") as HTMLSelectElement;
    const failure = [...select.options].find((o) => o.textContent === "wrong password")!;

    choose(failure.value);
    const shown = messageTexts();
    expect(shown).toHaveLength(2);
    expect(shown[0]).toContain("POST /login");
    expect(shown[1]).toContain("401 invalid");
    expect(shown.join(" ")).not.toContain("429 slow down");
    expect(shown.join(" ")).not.toContain("200 session");
    expect(shown.join(" ")).not.toContain("POST /refresh");
    expect(shown.join(" ")).not.toContain("GET /dashboard");
    expect(screen.queryByText("After sign in")).toBeNull();
    expect(screen.getByTestId("sequence-stops").textContent).toBe("The request stops here.");

    choose("working");
    const working = messageTexts();
    expect(working.join(" ")).toContain("POST /refresh");
    expect(working.join(" ")).toContain("200 new token");
    expect(working.join(" ")).toContain("GET /dashboard");
    expect(working.join(" ")).not.toContain("401 invalid");
    expect(working.join(" ")).not.toContain("429 slow down");
    expect(screen.queryByTestId("sequence-stops")).toBeNull();

    choose("all");
    const every = messageTexts();
    expect(every.join(" ")).toContain("401 invalid");
    expect(every.join(" ")).toContain("429 slow down");
    expect(every.join(" ")).toContain("POST /refresh");
    expect(screen.queryByTestId("sequence-stops")).toBeNull();
  });

  it("offers every path, everything working, and each failure by name", () => {
    render(<SequenceReader diagram={readSequenceDiagram(AUTH)!} />);
    const select = screen.getByLabelText("Show") as HTMLSelectElement;
    expect([...select.options].map((o) => o.textContent)).toEqual([
      "Every path",
      "Everything working",
      "wrong password",
      "rate limited",
    ]);
    expect(select.value).toBe("all");
  });
});

describe("GRPH-3254 sections that fold", () => {
  it("folds a named section and a block, and opens them again", () => {
    render(<SequenceReader diagram={readSequenceDiagram(AUTH)!} />);
    expect(messageTexts().length).toBeGreaterThan(0);
    const section = screen.getByTestId("sequence-section-s0");
    fireEvent.click(screen.getByTestId("sequence-fold-s0"));
    expect(section.textContent).not.toContain("POST /login");
    expect(screen.getByTestId("sequence-reader").textContent).not.toContain("POST /login");
    expect(screen.getByTestId("sequence-fold-s0")).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(screen.getByTestId("sequence-fold-s0"));
    expect(section.textContent).toContain("POST /login");

    fireEvent.click(screen.getByTestId("sequence-fold-b1"));
    expect(screen.getByTestId("sequence-reader").textContent).not.toContain("POST /refresh");
    expect(screen.getByTestId("sequence-fold-b1")).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(screen.getByTestId("sequence-fold-b1"));
    expect(screen.getByTestId("sequence-reader").textContent).toContain("POST /refresh");
  });

  it("starts again at every path when the diagram changes", () => {
    const { rerender } = render(<SequenceReader diagram={readSequenceDiagram(AUTH)!} />);
    const select = screen.getByLabelText("Show") as HTMLSelectElement;
    const failure = [...select.options].find((o) => o.textContent === "wrong password")!;
    choose(failure.value);
    expect(messageTexts()).toHaveLength(2);
    const other = readSequenceDiagram(
      ["sequenceDiagram", "  A->>B: ask", "  alt ok", "    B-->>A: yes", "  else no", "    B-->>A: denied", "  end"].join("\n"),
    )!;
    rerender(<SequenceReader diagram={other} />);
    expect((screen.getByLabelText("Show") as HTMLSelectElement).value).toBe("all");
    expect(messageTexts().join(" ")).toContain("denied");
  });
});

describe("GRPH-3254 reading surface", () => {
  it("lists the participants and draws a citation in a message as a link", () => {
    const diagram = readSequenceDiagram(
      ["sequenceDiagram", "  participant B as Browser", "  B->>API: opens @prd:GRPH-P157"].join("\n"),
    )!;
    render(
      <SequenceReader
        diagram={diagram}
        citationVerdicts={{ "@prd:GRPH-P157": { resolved: true, reason: "" } }}
      />,
    );
    expect(screen.getByTestId("sequence-participants").textContent).toContain("Browser (B)");
    const link = screen.getByTestId("sequence-reader").querySelector('a[data-citation="@prd:GRPH-P157"]')!;
    expect(link.getAttribute("data-citation-state")).toBe("resolved");
  });

  it("draws a note as a reading line", () => {
    const diagram = readSequenceDiagram(
      ["sequenceDiagram", "  A->>B: ask", "  Note over B: Checks the password"].join("\n"),
    )!;
    render(<SequenceReader diagram={diagram} />);
    expect(screen.getByTestId("sequence-note").textContent).toContain("Checks the password");
  });
});

describe("GRPH-3254 bounce: the drawing keeps the picture and the meaning", () => {
  it("draws lifelines and arrows, and tells a reply, a lost message and a two-way message apart", () => {
    const diagram = readSequenceDiagram(
      [
        "sequenceDiagram",
        "  participant B as Browser",
        "  participant API",
        "  B->>API: POST /login",
        "  API-->>B: 200 session",
        "  API-xB: lost",
        "  B<<->>API: ping",
      ].join("\n"),
    )!;
    render(<SequenceReader diagram={diagram} />);
    expect(screen.getByTestId("sequence-picture")).toBeTruthy();
    expect(screen.getAllByTestId("sequence-lifeline")).toHaveLength(2);
    expect(screen.getAllByTestId("sequence-arrow").length).toBeGreaterThanOrEqual(4);
    const kinds = [...screen.getByTestId("sequence-picture").querySelectorAll("[data-testid='sequence-message']")].map(
      (el) => el.getAttribute("data-arrow-kind"),
    );
    expect(kinds).toEqual(["request", "reply", "lost", "two-way"]);
    expect(screen.getByTestId("sequence-lost")).toBeTruthy();
    const twoWay = screen.getByTestId("sequence-picture").querySelector("[data-arrow-kind='two-way'] line")!;
    expect(twoWay.getAttribute("marker-start") || twoWay.getAttribute("markerStart")).toBeTruthy();
  });

  it("shows participant names, decoded breaks and entity codes, and draws title and autonumber", () => {
    const diagram = readSequenceDiagram(
      [
        "sequenceDiagram",
        "  title Sign in",
        "  autonumber",
        "  participant B as Browser",
        "  participant API",
        "  B->>API: POST /login<br/>#35;1",
      ].join("\n"),
    )!;
    render(<SequenceReader diagram={diagram} />);
    expect(screen.getByTestId("sequence-title").textContent).toBe("Sign in");
    expect(screen.getAllByTestId("sequence-participant").map((el) => el.getAttribute("data-label"))).toEqual([
      "Browser",
      "API",
    ]);
    const message = screen.getByTestId("sequence-message");
    expect(message.getAttribute("aria-label")).toBe("1. Browser → API: POST /login #1");
    expect(message.textContent).toContain("POST /login");
    expect(message.textContent).toContain("#1");
    expect(message.textContent).not.toContain("#35;");
    expect(message.textContent).not.toContain("<br/>");
    expect(message.textContent).toContain("1.");
  });

  it("gives distinct Show names when two alts share a label and an else label", () => {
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
    render(<SequenceReader diagram={diagram} />);
    const select = screen.getByLabelText("Show") as HTMLSelectElement;
    const names = [...select.options].map((o) => o.textContent).slice(2);
    expect(names).toHaveLength(2);
    expect(names[0]).not.toBe(names[1]);
  });

  it("keeps folds reachable by keyboard and does not grow a sideways page scroll", () => {
    render(<SequenceReader diagram={readSequenceDiagram(AUTH)!} />);
    const fold = screen.getByTestId("sequence-fold-s0");
    fold.focus();
    expect(document.activeElement).toBe(fold);
    const root = screen.getByTestId("sequence-reader");
    expect(root.className).toContain("min-w-0");
    expect(root.className).toContain("overflow-x-hidden");
  });
});

const OIDC = [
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
  '  %% section "Callback"',
  "  IDP-->>B: 302 /auth/callback",
  "  alt code valid",
  "    API->>IDP: POST /token, see @item:GRPH-12",
  "    IDP-->>API: id_token",
  "  else code expired",
  "    API-->>B: 401 sign in again @item:GRPH-999",
  "  end",
  '  %% section "Signed-in pages"',
  "  loop every 10 minutes",
  "    B->>API: POST /auth/refresh",
  "    opt token near expiry",
  "      API->>IDP: POST /token (refresh)",
  "    end",
  "    API-->>B: 200 new session",
  "  end",
].join("\n");

function picture(): HTMLElement {
  return screen.getByTestId("sequence-picture");
}

/** Each drawn step as `number: label`, top to bottom. */
function drawnSteps(): string[] {
  return [...picture().querySelectorAll("[data-testid='sequence-message']")].map((el) => {
    const label = [...el.querySelectorAll("[data-testid='sequence-label-line']")].map((line) => line.textContent).join(" / ");
    return `${el.getAttribute("data-number")}: ${label}`;
  });
}

function box(el: Element): { left: number; right: number } {
  const x = Number(el.getAttribute("x"));
  return { left: x, right: x + Number(el.getAttribute("width")) };
}

describe("GRPH-3254 second bounce: the drawing is sized, labelled and folded on the picture", () => {
  it("gives a long participant name a box it fits, and neighbouring boxes do not overlap", () => {
    render(<SequenceReader diagram={readSequenceDiagram(OIDC)!} />);
    const heads = screen.getAllByTestId("sequence-participant");
    expect(heads.map((el) => el.getAttribute("data-label"))).toEqual([
      "Browser",
      "Graphban API",
      "Identity provider (OIDC)",
      "Database",
    ]);
    const boxes = heads.map((el) => box(el.querySelector("[data-testid='sequence-participant-box']")!));
    for (let i = 0; i + 1 < boxes.length; i++) {
      expect(boxes[i].right).toBeLessThan(boxes[i + 1].left);
    }
    heads.forEach((el, i) => {
      const lines = [...el.querySelectorAll("text")].map((line) => line.textContent ?? "");
      expect(lines.join(" ")).toBe(el.getAttribute("data-label"));
      // The longest line of the name, at the width budget of one character, is inside the box.
      const longest = Math.max(...lines.map((line) => line.length));
      expect(longest * 6).toBeLessThanOrEqual(boxes[i].right - boxes[i].left - 16);
    });
    // The long name wraps instead of running into its neighbour.
    expect(heads[2].querySelectorAll("text").length).toBeGreaterThan(1);
  });

  it("labels an arrow with its number and message only; the names stay in Steps as text", () => {
    render(<SequenceReader diagram={readSequenceDiagram(OIDC)!} />);
    const steps = drawnSteps();
    expect(steps[1]).toBe("2: 2. 302 to the identity provider / with state and nonce");
    // Mermaid's <br/> is a line break in the picture.
    expect(steps[2]).toBe("3: 3. GET /authorize / client_id, state, nonce");
    const labels = [...picture().querySelectorAll("[data-testid='sequence-label']")].map((el) => el.textContent ?? "");
    expect(labels).toHaveLength(10);
    for (const label of labels) {
      expect(label).not.toContain("Graphban API");
      expect(label).not.toContain("Browser");
      expect(label).not.toContain("Identity provider");
      expect(label).not.toContain("→");
      expect(label).not.toContain("⇢");
    }
    const text = screen.getAllByTestId("sequence-message-text").map((el) => el.textContent);
    expect(text[1]).toBe("2. Graphban API ⇢ Browser 302 to the identity provider with state and nonce");
  });

  it("keeps a label between the two lifelines its arrow joins", () => {
    render(<SequenceReader diagram={readSequenceDiagram(OIDC)!} />);
    const lifeline = new Map(
      screen.getAllByTestId("sequence-lifeline").map((el) => [el.getAttribute("data-id"), Number(el.getAttribute("x1"))]),
    );
    for (const message of picture().querySelectorAll("[data-testid='sequence-message']")) {
      const from = lifeline.get(message.getAttribute("data-from"))!;
      const to = lifeline.get(message.getAttribute("data-to"))!;
      const back = box(message.querySelector("[data-testid='sequence-label'] rect")!);
      expect(back.left).toBeGreaterThan(Math.min(from, to));
      expect(back.right).toBeLessThan(Math.max(from, to));
    }
  });

  it("puts a section's fold control on that section's header; closing hides its arrows and keeps the header", () => {
    render(<SequenceReader diagram={readSequenceDiagram(OIDC)!} />);
    // No fold controls outside the drawing.
    const folds = [...screen.getByTestId("sequence-reader").querySelectorAll("[data-testid^='sequence-fold-']")];
    expect(folds.map((el) => el.getAttribute("data-testid"))).toEqual([
      "sequence-fold-s0",
      "sequence-fold-s1",
      "sequence-fold-b0",
      "sequence-fold-s2",
      "sequence-fold-b1",
      "sequence-fold-b2",
    ]);
    for (const fold of folds) expect(picture().contains(fold)).toBe(true);

    const header = screen.getByTestId("sequence-section-header-s0");
    const control = within(header).getByRole("button", { name: "Start sign in, section" });
    expect(control).toBe(screen.getByTestId("sequence-fold-s0"));
    expect(control).toHaveAttribute("aria-expanded", "true");
    expect(control).toHaveAttribute("tabindex", "0");
    const section = screen.getByTestId("sequence-section-s0");
    expect(section.querySelectorAll("[data-testid='sequence-message']")).toHaveLength(3);

    fireEvent.keyDown(control, { key: "Enter" });
    expect(screen.getByTestId("sequence-fold-s0")).toHaveAttribute("aria-expanded", "false");
    expect(screen.getByTestId("sequence-section-s0").querySelectorAll("[data-testid='sequence-message']")).toHaveLength(0);
    expect(screen.getByTestId("sequence-section-header-s0").textContent).toContain("Start sign in");
    expect(screen.getByTestId("sequence-hidden-s0").textContent).toContain("3 steps hidden");
    // The other sections keep their arrows.
    expect(screen.getByTestId("sequence-section-s1").querySelectorAll("[data-testid='sequence-message']")).toHaveLength(4);

    fireEvent.keyDown(screen.getByTestId("sequence-fold-s0"), { key: " " });
    expect(screen.getByTestId("sequence-fold-s0")).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByTestId("sequence-section-s0").querySelectorAll("[data-testid='sequence-message']")).toHaveLength(3);
  });

  it("puts a block's fold control on that block's header, inside its section", () => {
    render(<SequenceReader diagram={readSequenceDiagram(OIDC)!} />);
    const blockHeader = screen.getByTestId("sequence-block-header-b1");
    const control = within(blockHeader).getByRole("button", { name: "loop every 10 minutes, loop block" });
    expect(screen.getByTestId("sequence-section-s2").contains(control)).toBe(true);
    expect(screen.getByTestId("sequence-section-s1").contains(control)).toBe(false);
    fireEvent.click(control);
    expect(screen.getByTestId("sequence-fold-b1")).toHaveAttribute("aria-expanded", "false");
    expect(screen.getByTestId("sequence-block-header-b1").textContent).toContain("loop every 10 minutes");
    expect(screen.getByTestId("sequence-section-s2").querySelectorAll("[data-testid='sequence-message']")).toHaveLength(0);
    expect(screen.queryByTestId("sequence-fold-b2")).toBeNull();
  });

  it("keeps every step's number when a section is closed and when Everything working is chosen", () => {
    render(<SequenceReader diagram={readSequenceDiagram(OIDC)!} />);
    const all = drawnSteps();
    expect(all.map((step) => step.split(":")[0])).toEqual(["1", "2", "3", "4", "5", "6", "7", "8", "9", "10"].slice(0, all.length));
    expect(all).toHaveLength(10);
    const numberOf = new Map(all.map((step) => [step.slice(step.indexOf(". ") + 2), step.split(":")[0]]));
    const textNumbers = (): string[] => screen.getAllByTestId("sequence-message-text").map((el) => el.textContent!.split(". ")[0]);

    fireEvent.click(screen.getByTestId("sequence-fold-s0"));
    const folded = drawnSteps();
    expect(folded.map((step) => step.split(":")[0])).toEqual(["4", "5", "6", "7", "8", "9", "10"]);
    for (const step of folded) expect(numberOf.get(step.slice(step.indexOf(". ") + 2))).toBe(step.split(":")[0]);
    expect(textNumbers()).toEqual(["4", "5", "6", "7", "8", "9", "10"]);
    fireEvent.click(screen.getByTestId("sequence-fold-s0"));

    choose("working");
    const working = drawnSteps();
    // Step 7 is the failure; the steps after it keep 8, 9 and 10.
    expect(working.map((step) => step.split(":")[0])).toEqual(["1", "2", "3", "4", "5", "6", "8", "9", "10"]);
    for (const step of working) expect(numberOf.get(step.slice(step.indexOf(". ") + 2))).toBe(step.split(":")[0]);
    expect(textNumbers()).toEqual(["1", "2", "3", "4", "5", "6", "8", "9", "10"]);

    const select = screen.getByLabelText("Show") as HTMLSelectElement;
    choose([...select.options].find((o) => o.textContent === "code expired")!.value);
    expect(drawnSteps().map((step) => step.split(":")[0])).toEqual(["1", "2", "3", "4", "7"]);
  });

  it("draws a citation in a message as a link in the picture, with its resolved or unresolved state", () => {
    render(
      <SequenceReader
        diagram={readSequenceDiagram(OIDC)!}
        citationVerdicts={{
          "@item:GRPH-12": { resolved: true },
          "@item:GRPH-999": { resolved: false, reason: "missing item" },
        }}
      />,
    );
    const resolved = picture().querySelector('a[data-citation="@item:GRPH-12"]')!;
    expect(resolved).not.toBeNull();
    expect(resolved.getAttribute("data-citation-state")).toBe("resolved");
    expect(resolved.getAttribute("href")).toContain("GRPH-12");
    expect(resolved.textContent).toBe("@item:GRPH-12");
    const missing = picture().querySelector('a[data-citation="@item:GRPH-999"]')!;
    expect(missing.getAttribute("data-citation-state")).toBe("unresolved");
    expect(missing.getAttribute("data-reason")).toBe("missing item");
    const step = missing.closest("[data-testid='sequence-message']")!;
    const mark = [...step.querySelectorAll("[data-citation-mark='unresolved']")].map((el) => el.textContent!.trim());
    expect(mark.join(" ")).toBe("— unresolved: missing item");
  });

  it("draws an unchecked citation as a link too", () => {
    render(<SequenceReader diagram={readSequenceDiagram(OIDC)!} />);
    const link = picture().querySelector('a[data-citation="@item:GRPH-12"]')!;
    expect(link.getAttribute("data-citation-state")).toBe("unchecked");
  });

  it("insets a nested block inside its parent's borders", () => {
    render(<SequenceReader diagram={readSequenceDiagram(OIDC)!} />);
    const outer = box(screen.getByTestId("sequence-block-b1").querySelector("[data-testid='sequence-block-box']")!);
    const inner = box(screen.getByTestId("sequence-block-b2").querySelector("[data-testid='sequence-block-box']")!);
    expect(inner.left).toBeGreaterThan(outer.left);
    expect(inner.right).toBeLessThan(outer.right);
    expect(screen.getByTestId("sequence-block-b2").getAttribute("data-depth")).toBe("1");
  });

  it("draws one unnamed section with no header, and scrolls a wide drawing in its own box", () => {
    const diagram = readSequenceDiagram(["sequenceDiagram", "  A->>B: hi", "  B-->>A: hello"].join("\n"))!;
    render(<SequenceReader diagram={diagram} />);
    expect(screen.queryByTestId("sequence-section-header-s0")).toBeNull();
    expect(screen.getByTestId("sequence-reader").querySelector("[data-testid^='sequence-fold-']")).toBeNull();
    expect(screen.getAllByTestId("sequence-message")).toHaveLength(2);
    const scroll = screen.getByTestId("sequence-scroll");
    expect(scroll.className).toContain("overflow-x-auto");
    expect(scroll).toHaveAttribute("tabindex", "0");
    expect(scroll.contains(picture())).toBe(true);
  });
});

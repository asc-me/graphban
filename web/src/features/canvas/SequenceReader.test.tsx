import { cleanup, fireEvent, render, screen } from "@testing-library/react";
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
    expect(message.textContent).toContain("Browser");
    expect(message.textContent).toContain("API");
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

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
    expect(screen.getByTestId("sequence-fold-s0")).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(screen.getByTestId("sequence-fold-s0"));
    expect(section.textContent).toContain("POST /login");

    fireEvent.click(screen.getByTestId("sequence-fold-b1"));
    expect(screen.getByTestId("sequence-block-b1").textContent).not.toContain("POST /refresh");
    fireEvent.click(screen.getByTestId("sequence-fold-b1"));
    expect(screen.getByTestId("sequence-block-b1").textContent).toContain("POST /refresh");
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

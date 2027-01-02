import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { LinkQuestion, type QuestionCard } from "@/features/links/LinkQuestion";

afterEach(cleanup);

const cards: QuestionCard[] = [
  { side: "from", tag: "CORE", text: "Pay in 30 days", why: "cash flow" },
  { side: "to", tag: "LEDG", text: "Pay in 60 days", why: "" },
];

function setup(over: Partial<React.ComponentProps<typeof LinkQuestion>> = {}) {
  const onChoose = vi.fn();
  const onText = vi.fn();
  render(
    <LinkQuestion heading="Which text stands?" rounds={4} cards={cards} owned={{ from: true, to: true }}
      canAnswer onChoose={onChoose} onText={onText} {...over} />,
  );
  return { onChoose, onText };
}

describe("LinkQuestion", () => {
  it("chooses a position", () => {
    const { onChoose } = setup();
    fireEvent.click(screen.getByRole("button", { name: "Choose LEDG's" }));
    expect(onChoose).toHaveBeenCalledWith("to");
    expect(screen.getByTestId("link-question-rounds").textContent).toContain("4 rounds");
  });

  it("sends a written answer to both agents", () => {
    const { onText } = setup();
    fireEvent.change(screen.getByLabelText("Or tell both agents what to do"), { target: { value: "  45 days " } });
    fireEvent.click(screen.getByRole("button", { name: "Send to both" }));
    expect(onText).toHaveBeenCalledWith("45 days");
  });

  it("says the other owner is needed when only one side is owned, and who chose", () => {
    setup({ owned: { from: true, to: false } });
    expect(screen.getByText(/the owner of LEDG needs to answer too/)).toBeTruthy();
    cleanup();
    setup({ owned: { from: true, to: false }, cards: [{ ...cards[0], chosenBy: "Ana" }, cards[1]] });
    expect(screen.getByTestId("question-chosen-from").textContent).toContain("Chosen by Ana");
  });

  it("shows a switch to turn on, or who can", () => {
    const on = vi.fn();
    setup({ missing: { name: "Open tickets", whoCan: null, onTurnOn: on } });
    fireEvent.click(screen.getByRole("button", { name: "Turn on Open tickets" }));
    expect(on).toHaveBeenCalled();
    cleanup();
    setup({ missing: { name: "Open tickets", whoCan: "an owner of LEDG" } });
    expect(screen.getByTestId("question-missing-action").textContent).toContain("Only an owner of LEDG");
  });

  it("has no buttons for a person who owns neither project", () => {
    setup({ canAnswer: false });
    expect(screen.queryAllByRole("button")).toHaveLength(0);
    expect(screen.getByTestId("question-owner-decides")).toBeTruthy();
  });
});

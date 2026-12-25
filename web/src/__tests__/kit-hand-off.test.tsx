import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { HandOff } from "@/components/kit/HandOff";

afterEach(() => cleanup());

// PRD-144 Kit components acceptance: "same vendor" shows when both vendors are equal, not when they differ.
describe("Hand-off acceptance (GRPH-2927)", () => {
  it("renders 'same vendor' when both vendors are equal", () => {
    render(
      <HandOff
        builder={{ vendor: "claude-code", model: "opus" }}
        reviewer={{ vendor: "anthropic", model: "sonnet" }}
      />,
    );
    expect(screen.getByText("same vendor")).toBeTruthy();
    expect(
      screen.getByTestId("hand-off").getAttribute("data-same-vendor"),
    ).toBe("true");
  });

  it("does not render 'same vendor' when the vendors differ", () => {
    render(
      <HandOff
        builder={{ vendor: "claude-code", model: "opus" }}
        reviewer={{ vendor: "codex", model: "gpt-5" }}
      />,
    );
    expect(screen.queryByText("same vendor")).toBeNull();
    expect(
      screen.getByTestId("hand-off").getAttribute("data-same-vendor"),
    ).toBe("false");
  });
});

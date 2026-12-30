import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { HandOff, sameVendor } from "./HandOff";

afterEach(() => cleanup());

const opus = { vendor: "claude-code", model: "opus", name: "GRPH-A1" };
const sonnet = { vendor: "anthropic", model: "sonnet", name: "GRPH-A2" };
const gpt = { vendor: "codex", model: "gpt-5", name: "GRPH-A3" };
const blank = { vendor: "", model: "" };

describe("sameVendor", () => {
  it("matches two models of one vendor across harness names", () => {
    expect(sameVendor(opus, sonnet)).toBe(true);
  });
  it("does not match different vendors", () => {
    expect(sameVendor(opus, gpt)).toBe(false);
  });
  it("does not match with no reviewer", () => {
    expect(sameVendor(opus, null)).toBe(false);
    expect(sameVendor(opus, undefined)).toBe(false);
  });
  it("two undeclared vendors are not a match", () => {
    expect(sameVendor(blank, { vendor: "undeclared", model: "" })).toBe(false);
  });
});

describe("HandOff", () => {
  it("draws builder, arrow and reviewer faces", () => {
    render(<HandOff builder={opus} reviewer={gpt} />);
    expect(
      screen.getByTestId("hand-off-builder").getAttribute("data-vendor"),
    ).toBe("Anthropic");
    expect(
      screen.getByTestId("hand-off-reviewer").getAttribute("data-vendor"),
    ).toBe("OpenAI");
    expect(screen.getByLabelText("hands off to")).toBeTruthy();
  });

  it("says 'no one yet' when there is no reviewer, and no same-vendor mark", () => {
    render(<HandOff builder={opus} reviewer={null} />);
    expect(screen.getByText("no one yet")).toBeTruthy();
    expect(screen.queryByTestId("hand-off-reviewer")).toBeNull();
    expect(screen.queryByText("same vendor")).toBeNull();
  });

  it("an undeclared face draws the undeclared mark rather than blank", () => {
    render(<HandOff builder={blank} />);
    expect(screen.getByTestId("hand-off-builder").querySelector('[data-testid="agent-face"]')).toHaveAttribute(
      "data-shape",
      "undeclared",
    );
  });
});

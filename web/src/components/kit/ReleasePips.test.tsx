import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { ReleasePips } from "./ReleasePips";

afterEach(() => cleanup());

describe("ReleasePips", () => {
  it("draws one pip per ticket the release waits for, filled when done", () => {
    render(<ReleasePips tickets={[{ id: "A-1", done: true }, { id: "A-2" }, { id: "A-3" }]} />);
    const pips = screen.getAllByTestId("release-pip");
    expect(pips).toHaveLength(3);
    expect(pips.map((p) => p.getAttribute("data-done"))).toEqual(["true", "false", "false"]);
    expect(screen.getByRole("img").getAttribute("aria-label")).toBe("Waits for 3 tickets, 1 done");
  });

  it("one ticket is one pip", () => {
    render(<ReleasePips tickets={[{ id: "A-1" }]} />);
    expect(screen.getAllByTestId("release-pip")).toHaveLength(1);
  });

  it("no tickets says so in words", () => {
    render(<ReleasePips tickets={[]} />);
    expect(screen.queryAllByTestId("release-pip")).toHaveLength(0);
    expect(screen.getByText("waits for no tickets")).toBeTruthy();
  });
});

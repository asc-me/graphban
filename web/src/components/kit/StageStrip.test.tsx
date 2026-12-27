import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { STAGE_LABEL, STAGES, StageStrip } from "./StageStrip";

afterEach(() => cleanup());

describe("StageStrip", () => {
  it("draws the seven stages in order, each with its count", () => {
    render(<StageStrip counts={{ spec: 1, plan: 2, build: 3, review: 4, merge: 5, release: 6, learn: 7 }} />);
    const cells = screen.getAllByTestId("stage-cell");
    expect(cells.map((c) => c.getAttribute("data-stage"))).toEqual([...STAGES]);
    expect(cells.map((c) => c.textContent)).toEqual(STAGES.map((s, i) => `${STAGE_LABEL[s]}${i + 1}`));
    expect(STAGES.map((s) => STAGE_LABEL[s])).toEqual(["Spec", "Plan", "Build", "Review", "Merge", "Release", "Learn"]);
  });

  it("a stage with no count shows 0 (Release stays empty)", () => {
    render(<StageStrip counts={{ build: 2 }} />);
    const release = screen.getAllByTestId("stage-cell").find((c) => c.getAttribute("data-stage") === "release")!;
    expect(release.getAttribute("data-count")).toBe("0");
  });

  it("marks the active stage", () => {
    render(<StageStrip counts={{}} active="review" />);
    const current = screen.getAllByTestId("stage-cell").filter((c) => c.getAttribute("aria-current") === "step");
    expect(current.map((c) => c.getAttribute("data-stage"))).toEqual(["review"]);
  });
});

import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";

import type { PictureTemplate } from "@/lib/types";
import { ReleaseStoryPicture, describePicture, pictureUsable } from "./ReleaseStoryPicture";

afterEach(cleanup);

const DRAW: Record<PictureTemplate, string> = {
  before_after_bars: "bars",
  before_after_screens: "screens",
  steps: "steps",
  allowed_refused: "allowed-refused",
  list_with_states: "list-states",
  page_outline: "page-outline",
};

const VALUES: Record<PictureTemplate, Record<string, unknown>> = {
  before_after_bars: { before: 881, after: 154, unit: "ms" },
  before_after_screens: { before: "55 px tall", after: "Full height" },
  steps: { steps: ["open", "click"] },
  allowed_refused: { allowed: ["read"], refused: ["write"] },
  list_with_states: { items: [{ label: "A connection has no label", state: "Agent can fix" }] },
  page_outline: { outline: ["Problem", "Goals"], title: "A PRD as a page" },
};

it("hides the drawing from a screen reader and names every value in text", () => {
  const p = { template: "allowed_refused" as const, values: { allowed: ["read"], refused: ["write"] } };
  const { container } = render(<ReleaseStoryPicture picture={p} />);
  expect(container.querySelector("[aria-hidden]")).toBeTruthy();
  expect(screen.getByTestId("story-picture-text").textContent).toBe(describePicture(p));
  expect(describePicture(p)).toContain("write");
});

it.each(Object.keys(DRAW) as PictureTemplate[])("draws the %s template as its own picture", (template) => {
  const picture = { template, values: VALUES[template] };
  const { container } = render(<ReleaseStoryPicture picture={picture} />);
  expect(container.querySelector(`[data-draw="${DRAW[template]}"]`)).toBeTruthy();
  for (const other of Object.values(DRAW)) {
    if (other !== DRAW[template]) expect(container.querySelector(`[data-draw="${other}"]`)).toBeNull();
  }
  if (template === "before_after_bars") {
    expect(container.querySelector('[data-bar="before"]')).toBeTruthy();
    expect(container.querySelector('[data-bar="after"]')).toBeTruthy();
  }
  if (template === "steps") {
    expect(container.querySelectorAll("[data-step]").length).toBe(2);
  }
});

it.each(Object.keys(DRAW) as PictureTemplate[])("draws nothing for %s when its values are missing", (template) => {
  for (const values of [{}, { before: "", after: null, steps: [], allowed: [], items: [], outline: [] }]) {
    const picture = { template, values };
    expect(pictureUsable(picture)).toBe(false);
    const { container } = render(<ReleaseStoryPicture picture={picture} />);
    expect(container.innerHTML).toBe("");
    cleanup();
  }
});

it("does not invent a zero bar or filler words", () => {
  expect(pictureUsable({ template: "before_after_bars", values: { before: 5 } })).toBe(false);
  const { container } = render(<ReleaseStoryPicture picture={{ template: "allowed_refused", values: { allowed: ["read"] } }} />);
  expect(container.querySelector("[data-refused]")).toBeNull();
  expect(container.querySelector("[data-draw]")?.textContent ?? "").not.toMatch(/refused/i);
});

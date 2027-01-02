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

it("draws allowed and refused as two labelled sides, each with a large mark and the story's entries", () => {
  const values = { allowed: ["read", "comment"], refused: ["write"] };
  const { container } = render(<ReleaseStoryPicture picture={{ template: "allowed_refused", values }} />);
  const draw = container.querySelector('[data-draw="allowed-refused"]')!;
  expect(draw.className).toContain("grid-cols-2");
  const allowed = draw.querySelector("[data-allowed]")!;
  const refused = draw.querySelector("[data-refused]")!;
  expect(allowed.querySelector('[data-mark="allowed"]')?.textContent).toBe("✓");
  expect(refused.querySelector('[data-mark="refused"]')?.textContent).toBe("✗");
  expect([...allowed.querySelectorAll("li")].map((li) => li.textContent)).toEqual(["read", "comment"]);
  expect([...refused.querySelectorAll("li")].map((li) => li.textContent)).toEqual(["write"]);
  expect(allowed.textContent).toContain("Allowed");
  expect(refused.textContent).toContain("Refused");
});

it("gives the one side a story holds the whole width", () => {
  const { container } = render(<ReleaseStoryPicture picture={{ template: "allowed_refused", values: { refused: ["write"] } }} />);
  const draw = container.querySelector('[data-draw="allowed-refused"]')!;
  expect(draw.className).toContain("grid-cols-1");
  expect(draw.querySelector("[data-allowed]")).toBeNull();
  expect(draw.textContent ?? "").not.toMatch(/allowed/i);
});

// A test cannot measure layout here, so this holds the rules the layout depends on (GRPH-3773):
// the area centres its drawing, the drawing stretches, and none of the three takes a percent
// height. Measured in a browser: with `h-full` on the figure and on the drawing, the figure's
// parent has no set height, so the drawing kept its content's height and did not fill the area.
it.each(Object.keys(DRAW) as PictureTemplate[])("centres the %s drawing in its area and stretches it to fill", (template) => {
  const { container } = render(<ReleaseStoryPicture picture={{ template, values: VALUES[template] }} />);
  const area = container.querySelector("[data-picture-area]")!;
  expect(area.className.split(" ")).toEqual(expect.arrayContaining(["flex", "flex-1", "items-center", "justify-center"]));
  const draw = area.querySelector("[data-draw]")!;
  expect(draw.parentElement).toBe(area);
  const classes = draw.className.split(" ");
  expect(classes).toContain("self-stretch");
  expect(classes).toContain("w-full");
  for (const el of [container.querySelector("figure")!, area, draw]) {
    expect(el.className.split(" ")).not.toContain("h-full");
  }
});

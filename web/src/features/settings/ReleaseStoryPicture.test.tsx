import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";

import { ReleaseStoryPicture, describePicture } from "./ReleaseStoryPicture";

afterEach(cleanup);

it("hides the drawing from a screen reader and names every value in text", () => {
  const p = { template: "allowed_refused" as const, values: { allowed: ["read"], refused: ["write"] } };
  const { container } = render(<ReleaseStoryPicture picture={p} />);
  expect(container.querySelector("[aria-hidden]")).toBeTruthy();
  expect(screen.getByTestId("story-picture-text").textContent).toBe(describePicture(p));
  expect(describePicture(p)).toContain("write");
});

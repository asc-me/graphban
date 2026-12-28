import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { DiagramCanvas } from "@/features/canvas/DiagramCanvas";

const SOURCE = [
  "flowchart LR",
  '  subgraph g["Group"]',
  "    a[A]",
  "    b[B]",
  "    c[C]",
  "  end",
  "  n[Neighbor]",
  "  a --> n",
  "  b --> n",
  "  c --> n",
].join("\n");

afterEach(() => cleanup());

function connections(): HTMLElement[] {
  return [...screen.getByTestId("diagram-canvas").querySelectorAll("[data-canvas-connection]")] as HTMLElement[];
}

describe("GRPH-3238 canvas groups", () => {
  it("closing a group with three connections to one neighbor draws one, and opening it draws three", () => {
    render(<DiagramCanvas source={SOURCE} />);
    expect(connections()).toHaveLength(3);
    fireEvent.click(screen.getByText("Group"));
    const closed = screen.getByTestId("diagram-canvas").querySelector('[data-canvas-group="g"]');
    expect(closed).toHaveAttribute("data-closed", "true");
    expect(closed).toHaveAttribute("data-box-count", "3");
    expect(closed?.textContent).toContain("3 boxes");
    expect(connections()).toHaveLength(1);
    expect(connections()[0]).toHaveAttribute("data-from", "g");
    expect(connections()[0]).toHaveAttribute("data-to", "n");
    fireEvent.click(closed!);
    expect(connections()).toHaveLength(3);
    expect(screen.getByTestId("diagram-canvas").querySelector('[data-canvas-group="g"]')).toHaveAttribute(
      "data-closed",
      "false",
    );
  });
});

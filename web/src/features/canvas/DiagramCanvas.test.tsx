import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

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

  it("draws a group that a connection names once, open and closed, and ends the connection at it", () => {
    const errors = vi.spyOn(console, "error").mockImplementation(() => {});
    render(<DiagramCanvas source={["flowchart LR", '  subgraph g["G"]', "    a[A]", "  end", "  g --> n"].join("\n")} />);
    const canvas = screen.getByTestId("diagram-canvas");
    const drawn = () => ({
      groups: [...canvas.querySelectorAll("[data-canvas-group]")].map((el) => el.getAttribute("data-canvas-group")),
      boxes: [...canvas.querySelectorAll("[data-canvas-box]")].map((el) => el.getAttribute("data-canvas-box")),
    });
    expect(drawn()).toEqual({ groups: ["g"], boxes: ["a", "n"] });
    expect(connections()).toHaveLength(1);
    expect(connections()[0]).toHaveAttribute("data-from", "g");
    expect(connections()[0]).toHaveAttribute("data-to", "n");
    fireEvent.click(screen.getByText("G"));
    expect(drawn()).toEqual({ groups: ["g"], boxes: ["n"] });
    expect(canvas.querySelector('[data-canvas-group="g"]')).toHaveAttribute("data-box-count", "1");
    expect(connections()).toHaveLength(1);
    expect(connections()[0]).toHaveAttribute("data-from", "g");
    // React reports two children with one key through console.error.
    expect(errors).not.toHaveBeenCalled();
    errors.mockRestore();
  });

  it("closing a group that lists boxes a connection used first joins their connections", () => {
    render(
      <DiagramCanvas
        source={["flowchart LR", "  a --> n", "  b --> n", '  subgraph g["G"]', "    a", "    b", "  end"].join("\n")}
      />,
    );
    expect(connections()).toHaveLength(2);
    fireEvent.click(screen.getByText("G"));
    const closed = screen.getByTestId("diagram-canvas").querySelector('[data-canvas-group="g"]');
    expect(closed?.textContent).toContain("2 boxes");
    expect(connections()).toHaveLength(1);
    expect(connections()[0]).toHaveAttribute("data-joined", "2");
  });

  it("draws a flow that loops back to its start, with every box and both labels", () => {
    render(
      <DiagramCanvas
        source={[
          "flowchart LR",
          "  start[Sign in] --> check{Password ok?}",
          "  check -->|no| start",
          "  check -->|yes| home[Home]",
        ].join("\n")}
      />,
    );
    const canvas = screen.getByTestId("diagram-canvas");
    expect([...canvas.querySelectorAll("[data-canvas-box]")].map((el) => el.textContent)).toEqual([
      "Password ok?",
      "Home",
      "Sign in",
    ]);
    expect(connections().map((el) => `${el.dataset.from}>${el.dataset.to}:${el.textContent}`)).toEqual([
      "start>check:",
      "check>start:no",
      "check>home:yes",
    ]);
  });

  it("draws two connections between the same boxes, each with its own label", () => {
    const errors = vi.spyOn(console, "error").mockImplementation(() => {});
    render(<DiagramCanvas source={["flowchart LR", "  a -->|ok| b", "  a -->|fails| b", "  b --> a"].join("\n")} />);
    expect(connections().map((el) => `${el.dataset.from}>${el.dataset.to}:${el.textContent}`)).toEqual([
      "a>b:ok",
      "a>b:fails",
      "b>a:",
    ]);
    const lines = connections().map((el) => el.querySelector("path")!.getAttribute("d"));
    expect(new Set(lines).size).toBe(3);
    // React reports two children with one key through console.error.
    expect(errors).not.toHaveBeenCalled();
    errors.mockRestore();
  });
});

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

const FLOW_SOURCE = [
  "flowchart LR",
  '  subgraph g["Group"]',
  "    a[A]",
  "    b[B]",
  "  end",
  "  c[C]",
  "  d[D]",
  "  a --> b",
  "  b --> c",
  '  %% flow "Walk"',
  "  %%   1. a > b: Inside the group",
  "  %%   2. b > c: Leaves the group",
].join("\n");

describe("GRPH-3239 follow a flow", () => {
  it("following a flow dims every box not in it, and a step inside a closed group highlights the group", () => {
    render(<DiagramCanvas source={FLOW_SOURCE} />);
    const canvas = screen.getByTestId("diagram-canvas");
    fireEvent.change(screen.getByLabelText("Follow a flow"), { target: { value: "Walk" } });

    const box = (id: string) => canvas.querySelector(`[data-canvas-box="${id}"]`);
    expect(box("d")).toHaveAttribute("data-dimmed", "true");
    expect(box("a")).not.toHaveAttribute("data-dimmed");
    expect(box("b")).not.toHaveAttribute("data-dimmed");
    expect(box("c")).not.toHaveAttribute("data-dimmed");
    expect(box("a")).toHaveAttribute("data-flow-numbers", "1");
    expect(screen.getByTestId("canvas-flow-step").textContent).toContain("1. Inside the group");

    fireEvent.click(screen.getByText("Group"));
    const closed = canvas.querySelector('[data-canvas-group="g"]');
    expect(closed).toHaveAttribute("data-closed", "true");
    expect(closed).toHaveAttribute("data-flow-highlight", "true");
    expect(closed).not.toHaveAttribute("data-dimmed");
    expect(screen.getByTestId("canvas-flow-step").textContent).toContain("inside Group");
    expect(box("d")).toHaveAttribute("data-dimmed", "true");

    fireEvent.click(screen.getByText("Next step"));
    expect(screen.getByTestId("canvas-flow-step").textContent).toContain("2. Leaves the group");
    expect(canvas.querySelector('[data-canvas-group="g"]')).not.toHaveAttribute("data-flow-highlight");
  });
});

const NESTED = [
  "flowchart TD",
  '  subgraph outer["Outer"]',
  '    subgraph inner["Inner"]',
  "      t[Target]",
  "    end",
  "    o[Other]",
  "  end",
  "  n[Neighbor]",
  "  t --> n",
].join("\n");

describe("GRPH-3240 finding things", () => {
  it("search selects a box inside a closed group and opens the groups around it", () => {
    render(<DiagramCanvas source={NESTED} />);
    const canvas = screen.getByTestId("diagram-canvas");
    fireEvent.click(screen.getByText("Outer"));
    expect(canvas.querySelector('[data-canvas-group="outer"]')).toHaveAttribute("data-closed", "true");
    expect(canvas.querySelector('[data-canvas-box="t"]')).toBeNull();

    fireEvent.change(screen.getByLabelText("Find a box"), { target: { value: "Target" } });
    fireEvent.click(screen.getByRole("option", { name: "Target" }));

    expect(canvas.querySelector('[data-canvas-group="outer"]')).toHaveAttribute("data-closed", "false");
    expect(canvas.querySelector('[data-canvas-group="inner"]')).toHaveAttribute("data-closed", "false");
    const found = canvas.querySelector('[data-canvas-box="t"]');
    expect(found).not.toBeNull();
    expect(found).toHaveAttribute("data-selected", "true");
  });

  it("says when a search matches nothing, and keeps Fit, zoom, drag and full screen on the canvas", () => {
    render(<DiagramCanvas source={NESTED} />);
    fireEvent.change(screen.getByLabelText("Find a box"), { target: { value: "zzz-nope" } });
    expect(screen.getByText("No box matches that.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Fit" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Zoom in" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Zoom out" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Full screen" })).toBeTruthy();
    expect(screen.getByLabelText("Diagram canvas").getAttribute("class")).toContain("touch-none");
  });

  it("shows an overview map when only part of the canvas is visible", () => {
    render(<DiagramCanvas source={NESTED} />);
    expect(screen.queryByTestId("canvas-overview")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Zoom in" }));
    fireEvent.click(screen.getByRole("button", { name: "Zoom in" }));
    expect(screen.getByTestId("canvas-overview")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Fit" }));
    expect(screen.queryByTestId("canvas-overview")).toBeNull();
  });
});


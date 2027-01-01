import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import * as React from "react";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { DiagramCanvas, leave, specHrefWithBack } from "@/features/canvas/DiagramCanvas";
import { pointsFromPath } from "@/lib/canvas";
import { readCanvasDiagram } from "@/lib/canvas/read";
import { useGraphFind } from "@/lib/graph/useGraphFind";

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

/** The line for one connection. Paths live in the wire layer, ahead of every label. */
function connectionPath(el: HTMLElement): Element {
  const canvas = el.closest("[data-testid='diagram-canvas']") as HTMLElement;
  const index = [...canvas.querySelectorAll("[data-canvas-connection]")].indexOf(el);
  const path = canvas.querySelectorAll("[data-canvas-wires] > path")[index];
  if (!path || path.tagName.toLowerCase() !== "path") throw new Error(`connection ${index} has no wire`);
  return path;
}

/**
 * Every connection's path, in list order. Falls back to a path nested in the connection
 * so a renderer that paints path, rect and text per connection still has paths to order.
 */
function connectionPaths(root: ParentNode): Element[] {
  const wires = [...root.querySelectorAll("[data-canvas-wires] > path")];
  if (wires.length > 0) return wires;
  return [...root.querySelectorAll("[data-canvas-connection] > path")];
}

/** A later connection's path paints before an earlier connection's label, not only before its own. */
function expectPathsPaintBeforeLabels(root: ParentNode): void {
  const paths = connectionPaths(root);
  const groups = [...root.querySelectorAll("[data-canvas-connection]")];
  expect(paths, "one path per connection").toHaveLength(groups.length);
  expect(paths.length).toBeGreaterThan(1);
  for (let j = 0; j < paths.length; j++) {
    for (let i = 0; i < groups.length; i++) {
      const label = groups[i].querySelector("[data-label-background], text");
      if (!label) continue;
      const follows = paths[j].compareDocumentPosition(label) & Node.DOCUMENT_POSITION_FOLLOWING;
      expect(follows, `path ${j} paints before the label of connection ${i}`).not.toBe(0);
    }
  }
}

function labelBackgroundRect(el: Element): { x: number; y: number; w: number; h: number } {
  return {
    x: Number(el.getAttribute("x")),
    y: Number(el.getAttribute("y")),
    w: Number(el.getAttribute("width")),
    h: Number(el.getAttribute("height")),
  };
}

/** An orthogonal segment of a connection path runs through a label's background. */
function pathHitsRect(d: string, rect: { x: number; y: number; w: number; h: number }): boolean {
  const points = pointsFromPath(d);
  const left = rect.x;
  const right = rect.x + rect.w;
  const top = rect.y;
  const bottom = rect.y + rect.h;
  for (let i = 0; i + 1 < points.length; i++) {
    const a = points[i];
    const b = points[i + 1];
    const horizontal = Math.abs(a.y - b.y) < 0.05;
    const vertical = Math.abs(a.x - b.x) < 0.05;
    if (horizontal && a.y >= top && a.y <= bottom && Math.max(a.x, b.x) > left && Math.min(a.x, b.x) < right) {
      return true;
    }
    if (vertical && a.x >= left && a.x <= right && Math.max(a.y, b.y) > top && Math.min(a.y, b.y) < bottom) {
      return true;
    }
  }
  return false;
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
    const lines = connections().map((el) => connectionPath(el).getAttribute("d"));
    expect(new Set(lines).size).toBe(3);
    // React reports two children with one key through console.error.
    expect(errors).not.toHaveBeenCalled();
    errors.mockRestore();
  });

  it("draws an opaque background behind every connection label, covering its text, and none without a label", () => {
    render(<DiagramCanvas source={["flowchart LR", "  a -->|ok| b", "  a -->|fails| b", "  b --> a"].join("\n")} />);
    const backgrounds: { x: number; y: number; w: number; h: number }[] = [];
    for (const el of connections()) {
      const text = el.querySelector("text");
      const bg = el.querySelector("[data-label-background]");
      if (!text) {
        expect(bg, "no background where there is no label").toBeNull();
        continue;
      }
      expect(bg, `label "${text.textContent}" has a background`).not.toBeNull();
      // The background covers the text. The line is not a child of this group: every
      // path is painted in an earlier layer, including paths of later connections.
      expect([...el.children].map((child) => child.tagName)).toEqual(["rect", "text"]);
      expect(bg!.compareDocumentPosition(text) & Node.DOCUMENT_POSITION_FOLLOWING).not.toBe(0);
      expect(bg!.getAttribute("class")).toContain("fill-surface-2");
      // Drawn at the widths the layout added up, on every system (GRPH-3580).
      expect(text.getAttribute("text-rendering")).toBe("geometricPrecision");
      const x = Number(bg!.getAttribute("x"));
      const y = Number(bg!.getAttribute("y"));
      const w = Number(bg!.getAttribute("width"));
      const h = Number(bg!.getAttribute("height"));
      expect(w).toBeGreaterThan(0);
      expect(h).toBeGreaterThan(0);
      const tx = Number(text.getAttribute("x"));
      const ty = Number(text.getAttribute("y"));
      expect(x).toBeLessThan(tx);
      expect(x + w).toBeGreaterThan(tx);
      expect(y).toBeLessThan(ty);
      expect(y + h).toBeGreaterThan(ty);
      backgrounds.push({ x, y, w, h });
    }
    expect(backgrounds).toHaveLength(2);
    const [a, b] = backgrounds;
    const apart = a.x + a.w <= b.x || b.x + b.w <= a.x || a.y + a.h <= b.y || b.y + b.h <= a.y;
    expect(apart, "the two label backgrounds do not overlap").toBe(true);
    expectPathsPaintBeforeLabels(screen.getByTestId("diagram-canvas"));
  });

  // The first diagram of DOC-647c7c2dfe, the one a later connection's line runs through.
  const REPORTED = [
    "flowchart LR",
    "  %% type: architecture",
    '  %% flow "An hourly check"',
    "  %%   1. checker > run: Asks for the live spec's expectations",
    "  %%   2. run > specs: Reads the live version only",
    "  %%   3. checker > product: Reads the facts, changes nothing",
    "  %%   4. checker > run: Posts what it found",
    '  %% flow "A difference that needs code"',
    "  %%   1. run > line: A person releases one fix",
    "  %%   2. build > line: Agents pick up the fix, build it and review it",
    "  %%   3. build > product: A release is installed",
    "  %%   4. checker > product: The next check sees it is fixed",
    '  %% flow "The spec was wrong"',
    "  %%   1. run > specs: A person accepts a corrected version",
    "  subgraph server [One Graphban server]",
    "    build[Build]",
    "    run[Run]",
    "    subgraph shared [Shared by both]",
    "      specs[(Specs)]",
    "      line[Maintenance line]",
    "      rules[Rules]",
    "      stack[Stack map]",
    "      audit[People and history]",
    "    end",
    "  end",
    "  subgraph site [Where the product runs]",
    "    checker[Run checker]",
    "    product[Live product]",
    "  end",
    "  build -->|writes and locks| specs",
    "  build -->|takes fixes from| line",
    "  build --> rules",
    "  build --> audit",
    "  run -->|reads the live version| specs",
    "  run -->|adds released fixes| line",
    "  run --> rules",
    "  run --> stack",
    "  run --> audit",
    "  checker -->|expectations and results| run",
    "  checker -->|reads only| product",
    "  build -->|release| product",
  ].join("\n");

  it("paints later connections under earlier labels on the reported diagram", () => {
    render(<DiagramCanvas source={REPORTED} />);
    const canvas = screen.getByTestId("diagram-canvas");
    expect(connections()).toHaveLength(12);
    expectPathsPaintBeforeLabels(canvas);
    // This label has no clear place in its crowded gap, so later connections cross it.
    // The background hides them only when their paths are painted first. It stays on its own
    // line all the same (GRPH-3580): moved off to a clear place, it would name no line.
    for (const name of ["writes and locks"]) {
      const group = connections().find((el) => el.textContent === name);
      expect(group, name).toBeTruthy();
      const bg = group!.querySelector("[data-label-background]")!;
      const rect = labelBackgroundRect(bg);
      const foreign = connectionPaths(canvas).filter(
        (path) => path !== connectionPath(group!) && pathHitsRect(path.getAttribute("d") ?? "", rect),
      );
      expect(foreign.length, `${name} is crossed by another connection`).toBeGreaterThan(0);
      for (const path of foreign) {
        expect(path.compareDocumentPosition(bg) & Node.DOCUMENT_POSITION_FOLLOWING, name).not.toBe(0);
        const text = group!.querySelector("text")!;
        expect(path.compareDocumentPosition(text) & Node.DOCUMENT_POSITION_FOLLOWING, name).not.toBe(0);
      }
    }
    // GRPH-3364: this one used to be crossed too, and now stands where no other line runs.
    const moved = connections().find((el) => el.textContent === "takes fixes from")!;
    const movedRect = labelBackgroundRect(moved.querySelector("[data-label-background]")!);
    expect(
      connectionPaths(canvas).filter(
        (path) => path !== connectionPath(moved) && pathHitsRect(path.getAttribute("d") ?? "", movedRect),
      ),
    ).toHaveLength(0);
  });
});

describe("GRPH-3580 a label's background is painted like the ground behind it", () => {
  const SOURCE = [
    "flowchart LR",
    '  subgraph outer["Outer"]',
    "    a[A]",
    '    subgraph inner["Inner"]',
    "      b[B]",
    "      c[C]",
    "    end",
    "  end",
    "  d[D] -->|outside| e[E]",
    "  b -->|within| c",
  ].join("\n");
  const layersOf = (name: string) => {
    const group = connections().find((el) => el.textContent === name)!;
    return [...group.querySelectorAll("rect")].map((el) => ({
      fill: el.style.fill,
      opacity: el.getAttribute("fill-opacity"),
    }));
  };
  const frame = (id: string) =>
    screen.getByTestId("diagram-canvas").querySelector(`[data-canvas-group="${id}"] rect`) as SVGRectElement;

  it("is the panel outside a group and the group's own fill inside one", () => {
    render(<DiagramCanvas source={SOURCE} />);
    expect(layersOf("outside")).toEqual([{ fill: "", opacity: null }]);
    expect(frame("inner").getAttribute("class")).toContain("fill-surface ");
    expect(layersOf("within")).toEqual([{ fill: "var(--color-surface)", opacity: null }]);
  });

  it("repeats every tint around it, outermost first, when Show colours the groups", () => {
    render(<DiagramCanvas source={SOURCE} />);
    fireEvent.change(screen.getByLabelText("Show"), { target: { value: "group" } });
    const tint = (id: string) => ({ fill: frame(id).style.fill, opacity: frame(id).getAttribute("fill-opacity") });
    expect(tint("inner").opacity).toBe("0.18");
    expect(layersOf("within")).toEqual([{ fill: "", opacity: null }, tint("outer"), tint("inner")]);
    expect(layersOf("outside")).toEqual([{ fill: "", opacity: null }]);
  });

  it("matches on both sides of a group's border a label lies across", () => {
    const name = "a label with far more words than the group around it has room for";
    render(<DiagramCanvas source={["flowchart TB", '  subgraph g["G"]', `    a[A] -->|${name}| b[B]`, "  end"].join("\n")} />);
    const span = (el: Element) => [Number(el.getAttribute("x")), Number(el.getAttribute("x")) + Number(el.getAttribute("width"))];
    const [left, right] = span(frame("g"));
    const layers = [...connections().find((el) => el.textContent === name)!.querySelectorAll("rect")];
    expect(layers.map((el) => el.style.fill)).toEqual(["", "var(--color-surface)"]);
    const [from, to] = span(layers[0]);
    expect(from < left || to > right, "the label reaches out of the group").toBe(true);
    // The group's colour stops where the group does.
    expect(span(layers[1])).toEqual([Math.max(from, left), Math.min(to, right)]);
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

describe("GRPH-3314 the step number goes on the connection in the step's direction", () => {
  const MUTUAL = [
    "flowchart LR",
    "  a[A] --> b[B]",
    "  b --> a",
    '  %% flow "Walk"',
    "  %%   1. a > b: Forward",
  ].join("\n");

  it("numbers only the connection in the step's direction, not the reverse one", () => {
    render(<DiagramCanvas source={MUTUAL} />);
    fireEvent.change(screen.getByLabelText("Follow a flow"), { target: { value: "Walk" } });
    const forward = connections().find((el) => el.dataset.from === "a" && el.dataset.to === "b")!;
    const reverse = connections().find((el) => el.dataset.from === "b" && el.dataset.to === "a")!;
    expect(forward).toHaveAttribute("data-flow-step", "1");
    expect(forward.querySelector("[data-flow-number]")?.textContent).toBe("1");
    expect(reverse).not.toHaveAttribute("data-flow-step");
    expect(reverse.querySelector("[data-flow-number]")).toBeNull();
  });

  it("still numbers the joined connection that stands for a step between closed groups", () => {
    render(
      <DiagramCanvas
        source={[
          "flowchart LR",
          '  subgraph g["From"]',
          "    a[A]",
          "    a2[A2]",
          "  end",
          '  subgraph h["To"]',
          "    b[B]",
          "  end",
          "  a --> b",
          "  a2 --> b",
          "  b --> a",
          '  %% flow "Walk"',
          "  %%   1. a > b: Across",
        ].join("\n")}
      />,
    );
    fireEvent.change(screen.getByLabelText("Follow a flow"), { target: { value: "Walk" } });
    fireEvent.click(screen.getByText("From"));
    fireEvent.click(screen.getByText("To"));
    const joined = connections().find((el) => el.dataset.from === "g" && el.dataset.to === "h")!;
    const reverse = connections().find((el) => el.dataset.from === "h" && el.dataset.to === "g")!;
    expect(joined).toHaveAttribute("data-joined", "2");
    expect(joined).toHaveAttribute("data-flow-step", "1");
    expect(joined.querySelector("[data-flow-number]")?.textContent).toBe("1");
    expect(reverse).not.toHaveAttribute("data-flow-step");
    expect(reverse.querySelector("[data-flow-number]")).toBeNull();
  });
});

describe("GRPH-3308 connections a flow does not use", () => {
  const REPORTED = [
    "flowchart LR",
    "  run[Run]",
    "  line[Line]",
    "  build[Build]",
    "  product[Product]",
    "  checker[Checker]",
    "  run --> line",
    "  build --> line",
    "  build --> product",
    "  checker --> product",
    "  checker -->|expectations and results| run",
    '  %% flow "A difference that needs code"',
    "  %%   1. run > line: Run to line",
    "  %%   2. build > line: Build to line",
    "  %%   3. build > product: Build to product",
    "  %%   4. checker > product: Checker to product",
  ].join("\n");

  const connection = (from: string, to: string) =>
    screen
      .getByTestId("diagram-canvas")
      .querySelector(`[data-canvas-connection][data-from="${from}"][data-to="${to}"]`);

  it("dims a connection no step uses even when both its boxes are in the flow", () => {
    render(<DiagramCanvas source={REPORTED} />);
    fireEvent.change(screen.getByLabelText("Follow a flow"), {
      target: { value: "A difference that needs code" },
    });
    const canvas = screen.getByTestId("diagram-canvas");
    expect(canvas.querySelector('[data-canvas-box="checker"]')).not.toHaveAttribute("data-dimmed");
    expect(canvas.querySelector('[data-canvas-box="run"]')).not.toHaveAttribute("data-dimmed");
    expect(connection("checker", "run")).toHaveAttribute("data-dimmed", "true");
    for (const [from, to] of [
      ["run", "line"],
      ["build", "line"],
      ["build", "product"],
      ["checker", "product"],
    ]) {
      expect(connection(from, to)).not.toHaveAttribute("data-dimmed");
    }
  });

  it("keeps only the direction a step uses bright when two boxes point at each other", () => {
    render(
      <DiagramCanvas
        source={["flowchart LR", "  a --> b", "  b --> a", '  %% flow "One way"', "  %%   1. a > b: Forward"].join("\n")}
      />,
    );
    fireEvent.change(screen.getByLabelText("Follow a flow"), { target: { value: "One way" } });
    expect(connection("a", "b")).not.toHaveAttribute("data-dimmed");
    expect(connection("b", "a")).toHaveAttribute("data-dimmed", "true");
  });

  it("keeps the joined connection bright for a step whose ends sit in closed groups", () => {
    render(
      <DiagramCanvas
        source={[
          "flowchart LR",
          '  subgraph one["One"]',
          "    a1[A1]",
          "    a2[A2]",
          "  end",
          '  subgraph two["Two"]',
          "    b1[B1]",
          "    b2[B2]",
          "  end",
          "  a1 --> b1",
          "  a2 --> b2",
          '  %% flow "Cross"',
          "  %%   1. a1 > b1: Used",
        ].join("\n")}
      />,
    );
    fireEvent.change(screen.getByLabelText("Follow a flow"), { target: { value: "Cross" } });
    expect(connection("a1", "b1")).not.toHaveAttribute("data-dimmed");
    expect(connection("a2", "b2")).toHaveAttribute("data-dimmed", "true");
    fireEvent.click(screen.getByText("One"));
    expect(connection("one", "b1")).not.toHaveAttribute("data-dimmed");
    expect(connection("one", "b2")).toHaveAttribute("data-dimmed", "true");
    fireEvent.click(screen.getByText("Two"));
    const joined = connection("one", "two");
    expect(joined).toHaveAttribute("data-joined", "2");
    expect(joined).not.toHaveAttribute("data-dimmed");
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

  it("Fit gives back the view the canvas opens with, not a smaller one", () => {
    // One row, left to right: the wide, low shape that padding the fit again shrinks most.
    render(<DiagramCanvas source={["flowchart LR", "  a[A] --> b[B]", "  b --> c[C]"].join("\n")} />);
    const scene = () => screen.getByLabelText("Diagram canvas").querySelector("g")!.getAttribute("transform");
    const opening = scene();
    expect(opening).toBe("translate(0,0) scale(1)");

    fireEvent.click(screen.getByRole("button", { name: "Zoom in" }));
    fireEvent.click(screen.getByRole("button", { name: "Zoom in" }));
    expect(scene()).not.toBe(opening);
    fireEvent.click(screen.getByRole("button", { name: "Fit" }));
    expect(scene()).toBe(opening);

    fireEvent.click(screen.getByRole("button", { name: "Zoom out" }));
    expect(scene()).not.toBe(opening);
    fireEvent.click(screen.getByRole("button", { name: "Fit" }));
    expect(scene()).toBe(opening);
  });
});

function slash(target: Element = document.body): boolean {
  // fireEvent answers false when a listener called preventDefault, so true means the key was left alone.
  return fireEvent.keyDown(target, { key: "/" });
}

function LoneFind() {
  const find = useGraphFind(["a"], (id) => id);
  return <input ref={find.inputRef} aria-label="Find in graph" />;
}

describe("GRPH-3240 the / shortcut with several canvases on one page", () => {
  const FIRST = ["flowchart LR", "  a[A] --> b[B]"].join("\n");
  const SECOND = ["flowchart LR", "  c[C] --> d[D]"].join("\n");

  function two() {
    render(
      <>
        <DiagramCanvas source={FIRST} />
        <p>Prose between the diagrams.</p>
        <DiagramCanvas source={SECOND} />
      </>,
    );
    const [first, second] = screen.getAllByTestId("diagram-canvas");
    const [firstFind, secondFind] = screen.getAllByLabelText("Find a box");
    return { first, second, firstFind, secondFind };
  }

  it("leaves the key alone when the reader is on neither canvas", () => {
    const { firstFind, secondFind } = two();
    expect(slash(screen.getByText("Prose between the diagrams."))).toBe(true);
    expect(document.activeElement).not.toBe(firstFind);
    expect(document.activeElement).not.toBe(secondFind);
  });

  it("goes to the canvas under the pointer, and stops when the pointer leaves", () => {
    const { first, second, firstFind, secondFind } = two();
    fireEvent.pointerEnter(first);
    expect(slash()).toBe(false);
    expect(document.activeElement).toBe(firstFind);

    firstFind.blur();
    fireEvent.pointerLeave(first);
    fireEvent.pointerEnter(second);
    expect(slash()).toBe(false);
    expect(document.activeElement).toBe(secondFind);

    secondFind.blur();
    fireEvent.pointerLeave(second);
    expect(slash()).toBe(true);
    expect(document.activeElement).not.toBe(firstFind);
    expect(document.activeElement).not.toBe(secondFind);
  });

  it("goes to the canvas that holds the focus", () => {
    const { first, firstFind } = two();
    const zoom = first.querySelector<HTMLButtonElement>('button[aria-label="Zoom in"]')!;
    zoom.focus();
    expect(slash(zoom)).toBe(false);
    expect(document.activeElement).toBe(firstFind);
  });

  it("still focuses a find box that is alone on its page, as in the code and links graphs", () => {
    render(<LoneFind />);
    expect(slash()).toBe(false);
    expect(document.activeElement).toBe(screen.getByLabelText("Find in graph"));
  });
});

describe("GRPH-3241 access", () => {
  function press(key: string) {
    fireEvent.keyDown(document.activeElement ?? document.body, { key });
  }

  function focusedId(): string | null {
    return document.activeElement?.getAttribute("data-canvas-id") ?? null;
  }

  function reach(id: string) {
    const svg = screen.getByLabelText("Diagram canvas");
    if (document.activeElement !== svg && !svg.contains(document.activeElement)) svg.focus();
    for (let i = 0; i < 24 && focusedId() !== id; i++) press("ArrowRight");
    expect(focusedId()).toBe(id);
  }

  it("every box and group can be opened with the keyboard alone", () => {
    render(<DiagramCanvas source={NESTED} />);
    const canvas = screen.getByTestId("diagram-canvas");
    const svg = screen.getByLabelText("Diagram canvas");
    expect(svg).toHaveAttribute("tabindex", "0");
    expect(svg.querySelectorAll('[tabindex="0"]')).toHaveLength(0);

    svg.focus();
    const drawn = () =>
      [...canvas.querySelectorAll("[data-canvas-id]")].map((el) => el.getAttribute("data-canvas-id"));
    const reached = new Set<string>();
    for (let i = 0; i < drawn().length; i++) {
      press("ArrowRight");
      const id = focusedId();
      expect(id).toBeTruthy();
      reached.add(id!);
    }
    expect([...reached].sort()).toEqual([...drawn()].sort());

    reach("outer");
    press("Enter");
    expect(canvas.querySelector('[data-canvas-group="outer"]')).toHaveAttribute("data-closed", "true");
    expect(canvas.querySelector('[data-canvas-box="t"]')).toBeNull();
    press("Enter");
    expect(canvas.querySelector('[data-canvas-group="outer"]')).toHaveAttribute("data-closed", "false");
    expect(canvas.querySelector('[data-canvas-box="t"]')).not.toBeNull();

    reach("inner");
    press("Enter");
    expect(canvas.querySelector('[data-canvas-group="inner"]')).toHaveAttribute("data-closed", "true");
    press("Enter");
    expect(canvas.querySelector('[data-canvas-group="inner"]')).toHaveAttribute("data-closed", "false");

    for (const id of ["t", "o", "n"]) {
      reach(id);
      press("Enter");
      expect(canvas.querySelector(`[data-canvas-box="${id}"]`)).toHaveAttribute("data-selected", "true");
    }
  });

  const LINKED = ["flowchart LR", '  a["Sign in @item:GRPH-1"] --> b[Home]', "  b --> c[Away]"].join("\n");

  it("leaves Enter and Space on a link inside a box to the link", () => {
    render(<DiagramCanvas source={LINKED} />);
    const canvas = screen.getByTestId("diagram-canvas");
    reach("a");
    const link = canvas.querySelector<SVGAElement>('[data-canvas-box="a"] a[href]')!;
    act(() => link.focus());
    expect(document.activeElement).toBe(link);
    // fireEvent answers false when a handler cancelled the event.
    expect(fireEvent.keyDown(link, { key: "Enter" })).toBe(true);
    expect(fireEvent.keyDown(link, { key: " " })).toBe(true);
    expect(canvas.querySelector('[data-canvas-box="a"]')).not.toHaveAttribute("data-selected");
    expect(document.activeElement).toBe(link);
  });

  it("gives a box that holds a link a role that may contain one", () => {
    render(<DiagramCanvas source={LINKED} />);
    const canvas = screen.getByTestId("diagram-canvas");
    const linked = canvas.querySelector('[data-canvas-box="a"]')!;
    expect(linked).toHaveAttribute("role", "group");
    expect(linked).toHaveAttribute("aria-roledescription", "box");
    expect(linked.querySelector("a[href]")).not.toBeNull();
    expect(canvas.querySelector('[data-canvas-box="b"]')).toHaveAttribute("role", "button");
  });

  it("keeps focus on a link that takes it, and the arrows go on from its box", () => {
    render(<DiagramCanvas source={LINKED} />);
    const canvas = screen.getByTestId("diagram-canvas");
    reach("c");
    const link = canvas.querySelector<SVGAElement>('[data-canvas-box="a"] a[href]')!;
    act(() => link.focus());
    expect(document.activeElement).toBe(link);
    expect(canvas.querySelector('[data-canvas-box="a"]')).toHaveAttribute("data-focused", "true");
    press("ArrowRight");
    expect(focusedId()).toBe("b");
  });

  it("Enter acts on the box that was clicked, not on the one the arrows reached before", async () => {
    const user = userEvent.setup();
    render(<DiagramCanvas source={LINKED} />);
    const canvas = screen.getByTestId("diagram-canvas");
    const box = (id: string) => canvas.querySelector(`[data-canvas-box="${id}"]`)!;
    reach("b");
    await user.click(box("c"));
    expect(focusedId()).toBe("c");
    press("Enter");
    expect(box("c")).toHaveAttribute("data-selected", "true");
    expect(box("b")).not.toHaveAttribute("data-selected");
  });

  it("Enter acts on an open group whose frame was clicked", async () => {
    const user = userEvent.setup();
    render(<DiagramCanvas source={NESTED} />);
    const canvas = screen.getByTestId("diagram-canvas");
    reach("n");
    await user.click(canvas.querySelector('[data-canvas-group="outer"] rect')!);
    expect(focusedId()).toBe("outer");
    press("Enter");
    expect(canvas.querySelector('[data-canvas-group="outer"]')).toHaveAttribute("data-closed", "true");
    expect(canvas.querySelector('[data-canvas-box="n"]')).not.toHaveAttribute("data-selected");
  });

  it("Enter with focus on the canvas itself opens nothing, and the arrows go on from the last box", () => {
    render(<DiagramCanvas source={LINKED} />);
    const canvas = screen.getByTestId("diagram-canvas");
    reach("b");
    act(() => screen.getByLabelText("Diagram canvas").focus());
    press("Enter");
    expect(canvas.querySelector('[data-canvas-box="b"]')).not.toHaveAttribute("data-selected");
    press("ArrowRight");
    expect(focusedId()).toBe("c");
  });

  it("Escape clears the selection and puts focus back on the canvas", () => {
    render(<DiagramCanvas source={LINKED} />);
    const canvas = screen.getByTestId("diagram-canvas");
    reach("b");
    press("Enter");
    expect(canvas.querySelector('[data-canvas-box="b"]')).toHaveAttribute("data-selected", "true");
    press("Escape");
    expect(canvas.querySelector('[data-canvas-box="b"]')).not.toHaveAttribute("data-selected");
    expect(document.activeElement).toBe(screen.getByLabelText("Diagram canvas"));
    press("Enter");
    expect(canvas.querySelector("[data-selected]")).toBeNull();
  });

  /** Where a drawn node sits in the view, after the canvas's own pan and zoom. */
  function placed(node: Element) {
    const svg = screen.getByLabelText("Diagram canvas");
    const [, , width, height] = svg.getAttribute("viewBox")!.split(" ").map(Number);
    const [x, y, k] = svg.querySelector("g")!.getAttribute("transform")!.match(/-?[\d.]+(e-?\d+)?/g)!.map(Number);
    const rect = node.querySelector("rect")!;
    const at = (name: string) => Number(rect.getAttribute(name));
    const left = at("x") * k + x;
    const top = at("y") * k + y;
    return { left, top, right: left + at("width") * k, bottom: top + at("height") * k, width, height };
  }

  it("an arrow press slides the zoomed view to the box that takes focus", () => {
    render(<DiagramCanvas source={NESTED} />);
    const canvas = screen.getByTestId("diagram-canvas");
    const svg = screen.getByLabelText("Diagram canvas");
    for (let i = 0; i < 4; i++) fireEvent.click(screen.getByLabelText("Zoom in"));
    const outside = [...canvas.querySelectorAll("[data-canvas-box]")].filter((node) => {
      const at = placed(node);
      return at.left < 0 || at.top < 0 || at.right > at.width || at.bottom > at.height;
    });
    expect(outside.length).toBeGreaterThan(0);

    act(() => svg.focus());
    const count = canvas.querySelectorAll("[data-canvas-id]").length;
    for (let i = 0; i < count; i++) {
      press("ArrowRight");
      const node = document.activeElement!;
      const at = placed(node);
      // The corner a reader starts from is always shown. A box, which is small, is shown whole.
      expect(at.left).toBeGreaterThanOrEqual(0);
      expect(at.top).toBeGreaterThanOrEqual(0);
      expect(at.left).toBeLessThan(at.width);
      expect(at.top).toBeLessThan(at.height);
      if (node.hasAttribute("data-canvas-box")) {
        expect(at.right).toBeLessThanOrEqual(at.width);
        expect(at.bottom).toBeLessThanOrEqual(at.height);
      }
    }
  });

  it("an arrow press leaves the view alone when the box is already in it, and so does a click", async () => {
    const user = userEvent.setup();
    render(<DiagramCanvas source={NESTED} />);
    const canvas = screen.getByTestId("diagram-canvas");
    const svg = screen.getByLabelText("Diagram canvas");
    const transform = () => svg.querySelector("g")!.getAttribute("transform");
    const fit = transform();
    act(() => svg.focus());
    const count = canvas.querySelectorAll("[data-canvas-id]").length;
    for (let i = 0; i < count; i++) press("ArrowRight");
    expect(transform()).toBe(fit);

    for (let i = 0; i < 4; i++) fireEvent.click(screen.getByLabelText("Zoom in"));
    const zoomed = transform();
    await user.click(canvas.querySelector('[data-canvas-box="n"]')!);
    expect(focusedId()).toBe("n");
    expect(transform()).toBe(zoomed);
  });

  it("does not move focus when a group is closed with the mouse", () => {
    render(<DiagramCanvas source={NESTED} />);
    const canvas = screen.getByTestId("diagram-canvas");
    reach("n");
    act(() => (document.activeElement as SVGElement).blur());
    expect(document.activeElement).toBe(document.body);
    fireEvent.click(screen.getByText("Outer"));
    expect(canvas.querySelector('[data-canvas-group="outer"]')).toHaveAttribute("data-closed", "true");
    expect(document.activeElement).toBe(document.body);
  });

  it("two versions with the same boxes and connections in a different layout show no change", () => {
    const across = ["flowchart LR", "  a[A] --> b[B]", "  b --> c[C]"].join("\n");
    const down = ["flowchart TD", "  a[A] --> b[B]", "  b --> c[C]"].join("\n");
    const { rerender } = render(<DiagramCanvas source={across} />);
    const acrossBox = screen.getByTestId("diagram-canvas").querySelector('[data-canvas-box="b"] rect');
    const acrossPlace = `${acrossBox?.getAttribute("x")},${acrossBox?.getAttribute("y")}`;
    rerender(<DiagramCanvas source={down} compareWith={across} />);
    const downBox = screen.getByTestId("diagram-canvas").querySelector('[data-canvas-box="b"] rect');
    const downPlace = `${downBox?.getAttribute("x")},${downBox?.getAttribute("y")}`;
    expect(downPlace).not.toBe(acrossPlace);
    expect(screen.getByTestId("canvas-what-changes")).toHaveTextContent("No change");
    expect(screen.getByTestId("canvas-compare")).toHaveTextContent("No changed boxes or connections");
    expect(screen.getByTestId("canvas-what-changes").querySelector("[data-change-box]")).toBeNull();
    expect(screen.getByTestId("canvas-compare").querySelector("li")).toBeNull();
  });

  it("lists a real box and connection change in What changes and Compare", () => {
    const before = ["flowchart LR", "  a[A] --> b[B]", "  b --> c[C]"].join("\n");
    const after = ["flowchart TD", "  a[A] --> b[B]", "  d[D]"].join("\n");
    render(<DiagramCanvas source={after} compareWith={before} />);
    const what = screen.getByTestId("canvas-what-changes");
    const compare = screen.getByTestId("canvas-compare");
    expect(what).toHaveTextContent("D — New");
    expect(what).toHaveTextContent("C — Goes away");
    expect(what).toHaveTextContent("b → c — Goes away");
    expect(compare).toHaveTextContent("Box d — New");
    expect(compare).toHaveTextContent("Box c — Goes away");
    expect(compare).toHaveTextContent("Connection b → c — Goes away");
    expect(what).not.toHaveTextContent("No change");
  });

  it("selecting a box shows its details and connections, and dims what it is not connected to", async () => {
    const user = userEvent.setup();
    render(
      <DiagramCanvas
        source={["flowchart LR", "  a[A] --> b[B]", "  b --> c[C]", "  d[D]"].join("\n")}
      />,
    );
    const canvas = screen.getByTestId("diagram-canvas");
    await user.click(canvas.querySelector('[data-canvas-box="b"]')!);
    const inspector = screen.getByTestId("canvas-inspector");
    expect(inspector).toHaveTextContent("B");
    expect(inspector).toHaveTextContent("a → b");
    expect(inspector).toHaveTextContent("b → c");
    expect(canvas.querySelector('[data-canvas-box="a"]')).not.toHaveAttribute("data-dimmed");
    expect(canvas.querySelector('[data-canvas-box="c"]')).not.toHaveAttribute("data-dimmed");
    expect(canvas.querySelector('[data-canvas-box="d"]')).toHaveAttribute("data-dimmed", "true");
  });

  it("Show colors the map by group, and each color has its word", async () => {
    const user = userEvent.setup();
    render(<DiagramCanvas source={SOURCE} />);
    await user.selectOptions(screen.getByLabelText("Show"), "group");
    const canvas = screen.getByTestId("diagram-canvas");
    expect(canvas.querySelector('[data-canvas-box="a"] [data-show-word="Group"]')).not.toBeNull();
    expect(canvas.querySelector('[data-canvas-box="n"] [data-show-word="ungrouped"]')).not.toBeNull();
  });

  it("a spec citation opens the spec with a way back to this diagram", () => {
    const went = vi.spyOn(leave, "to").mockImplementation(() => undefined);
    window.history.replaceState(null, "", "/prds/documents/DOC-2?tab=map#flow");
    try {
      render(
        <DiagramCanvas
          source={['flowchart LR', '  a["See @prd:GRPH-P157#the-canvas"] --> b["@code:web/src/App.tsx"]'].join("\n")}
        />,
      );
      const canvas = screen.getByTestId("diagram-canvas");
      const spec = canvas.querySelector('[data-canvas-box="a"] a[href]')!;
      // The link itself is the spec's own address, as every citation's is.
      expect(spec.getAttribute("href")).toBe("/prds/GRPH-P157#the-canvas");
      // A new tab leaves this page open: nothing to come back to.
      expect(fireEvent.click(spec, { ctrlKey: true })).toBe(true);
      expect(went).not.toHaveBeenCalled();
      // A plain click leaves this page, so it carries the way back, before the section.
      expect(fireEvent.click(spec)).toBe(false);
      expect(went).toHaveBeenCalledTimes(1);
      expect(went).toHaveBeenCalledWith(
        "/prds/GRPH-P157?from=%2Fprds%2Fdocuments%2FDOC-2%3Ftab%3Dmap%23flow#the-canvas",
      );
      // A citation that is not a spec is followed as it is.
      const code = canvas.querySelector('[data-canvas-box="b"] a[href]')!;
      expect(fireEvent.click(code)).toBe(true);
      expect(went).toHaveBeenCalledTimes(1);
    } finally {
      went.mockRestore();
      window.history.replaceState(null, "", "/");
    }
  });

  it("puts the way back before the section, and after a query the address already has", () => {
    expect(specHrefWithBack("/prds/PRD-3", "/")).toBe("/prds/PRD-3?from=%2F");
    expect(specHrefWithBack("/prds/PRD-2#diagram-blocks", "/docs?x=1")).toBe(
      "/prds/PRD-2?from=%2Fdocs%3Fx%3D1#diagram-blocks",
    );
    expect(specHrefWithBack("/prds/PRD-2?v=3#s", "/a")).toBe("/prds/PRD-2?v=3&from=%2Fa#s");
  });

  it("opening, selecting and zooming store nothing", async () => {
    const user = userEvent.setup();
    const writes: string[] = [];
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const method = (init?.method ?? "GET").toUpperCase();
      if (method !== "GET" && method !== "HEAD") writes.push(`${method} ${String(input)}`);
      return new Response("{}", { status: 200 });
    });
    render(<DiagramCanvas source={SOURCE} />);
    const canvas = screen.getByTestId("diagram-canvas");
    await user.click(screen.getByText("Group"));
    await user.click(canvas.querySelector('[data-canvas-group="g"]')!);
    await user.click(canvas.querySelector('[data-canvas-box="n"]')!);
    await user.click(screen.getByLabelText("Zoom in"));
    expect(writes).toEqual([]);
    fetchSpy.mockRestore();
  });

  it("keeps the canvas from widening the page", () => {
    render(<DiagramCanvas source={NESTED} />);
    const root = screen.getByTestId("diagram-canvas");
    expect(root.className).toContain("max-w-full");
    expect(root.className).toContain("min-w-0");
    expect(root.className).toContain("overflow-x-hidden");
    const svg = screen.getByLabelText("Diagram canvas");
    expect(svg.getAttribute("width")).toBe("100%");
    expect(svg.getAttribute("class")).toContain("w-full");
    expect(svg.getAttribute("class")).toContain("max-w-full");
  });
});

function generatedSizeDiagram(): string {
  const lines = ["flowchart LR"];
  for (let g = 0; g < 10; g++) {
    lines.push(`  subgraph g${g}["Group ${g}"]`);
    for (let b = 0; b < 15; b++) lines.push(`    b${g * 15 + b}[Box ${g * 15 + b}]`);
    lines.push("  end");
  }
  for (let e = 0; e < 300; e++) lines.push(`  b${(e * 7) % 150} --> b${(e * 13 + 5) % 150}`);
  return lines.join("\n");
}

describe("GRPH-3243 size", () => {
  it("draws the generated diagram of 150 boxes and 300 connections", () => {
    render(<DiagramCanvas source={generatedSizeDiagram()} />);
    const canvas = screen.getByTestId("diagram-canvas");
    expect(canvas.querySelectorAll("[data-canvas-box]")).toHaveLength(150);
    expect(connections()).toHaveLength(300);
  });
});

describe("GRPH-3250 editing on the canvas", () => {
  const EDIT = ["flowchart LR", '  a["A"]', '  b["B"]', "  a --> b"].join("\n");
  const GROUPED = ["flowchart LR", '  subgraph g["G"]', '    a["A"]', "  end", '  b["B"]'].join("\n");

  function select(id: string) {
    fireEvent.click(screen.getByTestId("diagram-canvas").querySelector(`[data-canvas-box="${id}"]`)!);
  }

  it("add, rename, connect, move and remove each write text that reads back", () => {
    const writes: string[] = [];
    const { unmount } = render(<DiagramCanvas source={EDIT} onSource={(next) => writes.push(next)} />);
    fireEvent.click(screen.getByTestId("canvas-add-box"));
    expect(readCanvasDiagram(writes.at(-1)!)!.boxes.N1).toMatchObject({ label: "New" });
    select("b");
    fireEvent.change(screen.getByTestId("canvas-rename"), { target: { value: "Bee" } });
    fireEvent.blur(screen.getByTestId("canvas-rename"));
    expect(readCanvasDiagram(writes.at(-1)!)!.boxes.b.label).toBe("Bee");
    fireEvent.click(screen.getByTestId("canvas-connect"));
    expect(readCanvasDiagram(writes.at(-1)!)!.connections.map((c) => [c.from, c.to])).toContainEqual(["b", "a"]);
    fireEvent.click(screen.getByTestId("canvas-remove"));
    const removed = readCanvasDiagram(writes.at(-1)!)!;
    expect(Object.keys(removed.boxes)).toEqual(["a"]);
    expect(removed.connections).toEqual([]);
    unmount();

    const moves: string[] = [];
    render(<DiagramCanvas source={GROUPED} onSource={(next) => moves.push(next)} />);
    select("b");
    fireEvent.change(screen.getByTestId("canvas-move-to"), { target: { value: "g" } });
    expect(readCanvasDiagram(moves.at(-1)!)!.boxes.b.group).toBe("g");
    fireEvent.click(screen.getByTestId("canvas-add-group"));
    expect(readCanvasDiagram(moves.at(-1)!)!.groups.G1).toMatchObject({ label: "New group" });
  });

  it("a locked version and the Stack map show no editing controls and refuse the write", () => {
    const writes: string[] = [];
    render(<DiagramCanvas source={EDIT} onSource={(next) => writes.push(next)} locked />);
    expect(screen.queryByTestId("canvas-edit-bar")).toBeNull();
    select("b");
    expect(screen.getByTestId("canvas-inspector")).toBeTruthy();
    expect(screen.queryByTestId("canvas-box-edit")).toBeNull();
    expect(writes).toEqual([]);
  });

  it("a read-only canvas shows no editing controls", () => {
    render(<DiagramCanvas source={EDIT} />);
    expect(screen.queryByTestId("canvas-edit-bar")).toBeNull();
    select("b");
    expect(screen.queryByTestId("canvas-box-edit")).toBeNull();
  });

  it("leaving the rename field without typing writes nothing", () => {
    for (const line of ['a["One<br/>Two"]', "a --> b[B]", 'a["Alpha"]', 'a{"Ok; go | x"}']) {
      const writes: string[] = [];
      const { unmount } = render(
        <DiagramCanvas source={`flowchart TD\n  ${line}`} onSource={(next) => writes.push(next)} />,
      );
      select("a");
      const input = screen.getByTestId("canvas-rename");
      fireEvent.focus(input);
      fireEvent.blur(input);
      fireEvent.focus(input);
      fireEvent.keyDown(input, { key: "Enter" });
      fireEvent.blur(input);
      expect(writes).toEqual([]);
      unmount();
    }
  });

  it("leaving the field without typing writes nothing, even when the label changed underneath", () => {
    const writes: string[] = [];
    const onSource = (next: string) => writes.push(next);
    const { rerender } = render(<DiagramCanvas source={'flowchart TD\n  a["Alpha"]'} onSource={onSource} />);
    select("a");
    const input = screen.getByTestId("canvas-rename") as HTMLInputElement;
    fireEvent.focus(input);
    // Somebody else renames the box while the field is open: the field still shows Alpha.
    rerender(<DiagramCanvas source={'flowchart TD\n  a["Beta"]'} onSource={onSource} />);
    expect((screen.getByTestId("canvas-rename") as HTMLInputElement).value).toBe("Alpha");
    fireEvent.blur(screen.getByTestId("canvas-rename"));
    expect(writes).toEqual([]);
  });

  it("a rename writes when the typed text differs from the label the field showed", () => {
    const writes: string[] = [];
    render(<DiagramCanvas source={'flowchart TD\n  a["Alpha"]'} onSource={(next) => writes.push(next)} />);
    select("a");
    const input = screen.getByTestId("canvas-rename");
    fireEvent.focus(input);
    fireEvent.change(input, { target: { value: "Alphabet" } });
    fireEvent.change(input, { target: { value: "Alpha" } });
    fireEvent.blur(input);
    expect(writes).toEqual([]);
    fireEvent.focus(input);
    fireEvent.change(input, { target: { value: "Beta" } });
    fireEvent.blur(input);
    expect(writes).toEqual(['flowchart TD\n  a["Beta"]']);
  });

  it("a source from outside clears the search and the overlay, and an edit made here keeps them", () => {
    function Host({ other }: { other?: string }) {
      const [source, setSource] = React.useState(GROUPED);
      return <DiagramCanvas source={other ?? source} onSource={setSource} />;
    }
    const { rerender } = render(<Host />);
    const show = screen.getByLabelText("Show") as HTMLSelectElement;
    const findBox = screen.getByPlaceholderText("Find a box") as HTMLInputElement;
    fireEvent.change(show, { target: { value: "group" } });
    fireEvent.change(findBox, { target: { value: "A" } });
    fireEvent.click(screen.getByTestId("canvas-add-box"));
    expect(screen.getByTestId("diagram-canvas").querySelector('[data-canvas-box="N1"]')).toBeTruthy();
    expect((screen.getByLabelText("Show") as HTMLSelectElement).value).toBe("group");
    expect((screen.getByPlaceholderText("Find a box") as HTMLInputElement).value).toBe("A");
    rerender(<Host other={EDIT} />);
    expect((screen.getByLabelText("Show") as HTMLSelectElement).value).toBe("");
    expect((screen.getByPlaceholderText("Find a box") as HTMLInputElement).value).toBe("");
  });

  it("a stateful host keeps the rename input while a name with a space is typed", () => {
    function Host() {
      const [source, setSource] = React.useState(EDIT);
      return <DiagramCanvas source={source} onSource={setSource} />;
    }
    render(<Host />);
    select("a");
    const input = screen.getByTestId("canvas-rename") as HTMLInputElement;
    let typed = "";
    for (const ch of "Hello world") {
      typed += ch;
      fireEvent.change(input, { target: { value: typed } });
      expect(screen.getByTestId("canvas-rename")).toBeTruthy();
      expect((screen.getByTestId("canvas-rename") as HTMLInputElement).value).toBe(typed);
    }
    fireEvent.blur(screen.getByTestId("canvas-rename"));
    expect(screen.getByTestId("canvas-inspector")).toBeTruthy();
    expect(screen.getByTestId("diagram-canvas").querySelector('[data-canvas-box="a"]')?.getAttribute("aria-label")).toContain(
      "Hello world",
    );
  });
});

describe("GRPH-3252 user flows and logic flows", () => {
  const LANES = [
    "flowchart TD",
    "  person[Person] --> form[Sign-up form]",
    "  form --> check{Valid?}",
    "  check -->|yes| account[Account]",
    "  check -->|no| form",
    "  account --> welcome[Welcome email]",
    '  %% lane user "Person": person, form',
    '  %% lane app "App": check, account',
    '  %% lane email "Email": welcome',
  ].join("\n");

  function rectOf(el: Element) {
    const rect = el.querySelector("rect")!;
    const at = (name: string) => Number(rect.getAttribute(name));
    return { x: at("x"), y: at("y"), w: at("width"), h: at("height") };
  }

  it("a lane diagram places each step in its role's lane", () => {
    render(<DiagramCanvas source={LANES} />);
    const canvas = screen.getByTestId("diagram-canvas");
    const laneOf: Record<string, string> = {
      person: "user",
      form: "user",
      check: "app",
      account: "app",
      welcome: "email",
    };
    const frames = ["user", "app", "email"].map((lane) => ({
      lane,
      rect: rectOf(canvas.querySelector(`[data-lane="${lane}"]`)!),
    }));
    for (const { lane, rect } of frames) {
      expect(canvas.querySelector(`[data-lane="${lane}"]`)!.textContent).toContain(
        lane === "user" ? "Person" : lane === "app" ? "App" : "Email",
      );
      expect(rect.w).toBeGreaterThan(0);
      expect(rect.h).toBeGreaterThan(0);
    }
    for (const [box, lane] of Object.entries(laneOf)) {
      const b = rectOf(canvas.querySelector(`[data-canvas-box="${box}"]`)!);
      const f = frames.find((frame) => frame.lane === lane)!.rect;
      expect(b.x, `${box} sits in lane ${lane}`).toBeGreaterThanOrEqual(f.x);
      expect(b.y).toBeGreaterThanOrEqual(f.y);
      expect(b.x + b.w).toBeLessThanOrEqual(f.x + f.w);
      expect(b.y + b.h).toBeLessThanOrEqual(f.y + f.h);
    }
    // TD lanes stand beside each other as columns, in the order the text names them.
    const [user, app, email] = frames.map((frame) => frame.rect);
    expect(user.x + user.w).toBeLessThanOrEqual(app.x);
    expect(app.x + app.w).toBeLessThanOrEqual(email.x);
    // The flow reads down each lane: a step sits above the step it leads to.
    const yOf = (id: string) => rectOf(canvas.querySelector(`[data-canvas-box="${id}"]`)!).y;
    expect(yOf("person")).toBeLessThan(yOf("form"));
    expect(yOf("check")).toBeLessThan(yOf("account"));
    // The loop back to the form and the decision are drawn as connections.
    expect(connections()).toHaveLength(5);
  });

  const STATES = [
    "flowchart LR",
    '  subgraph hold["Hold"]',
    "    waiting[Waiting]",
    "    paused[Paused]",
    "  end",
    "  expired[Expired]",
    "  hold -->|the hold runs out| expired",
  ].join("\n");

  it("a connection from a group leaves the group's edge when open and its box when closed", () => {
    render(<DiagramCanvas source={STATES} />);
    const canvas = screen.getByTestId("diagram-canvas");
    const fromGroup = () => connections().filter((el) => el.dataset.from === "hold");
    const firstPoint = () => {
      const d = connectionPath(fromGroup()[0]).getAttribute("d")!;
      const [x, y] = d.match(/-?[\d.]+/g)!.map(Number);
      return { x, y };
    };
    const onEdge = (p: { x: number; y: number }, r: { x: number; y: number; w: number; h: number }) => {
      const near = (a: number, b: number) => Math.abs(a - b) < 0.01;
      const vertical = (near(p.x, r.x) || near(p.x, r.x + r.w)) && p.y >= r.y - 0.01 && p.y <= r.y + r.h + 0.01;
      const horizontal = (near(p.y, r.y) || near(p.y, r.y + r.h)) && p.x >= r.x - 0.01 && p.x <= r.x + r.w + 0.01;
      return vertical || horizontal;
    };
    // Open: one arrow from the group's frame, not one per state in it.
    expect(fromGroup()).toHaveLength(1);
    expect(fromGroup()[0]).toHaveAttribute("data-to", "expired");
    const open = rectOf(canvas.querySelector('[data-canvas-group="hold"]')!);
    expect(onEdge(firstPoint(), open)).toBe(true);

    fireEvent.click(screen.getByText("Hold"));
    const closed = canvas.querySelector('[data-canvas-group="hold"]')!;
    expect(closed).toHaveAttribute("data-closed", "true");
    expect(fromGroup()).toHaveLength(1);
    expect(onEdge(firstPoint(), rectOf(closed))).toBe(true);
  });

  const KINDS = [
    "flowchart LR",
    "  a[Form] --> b[Server]",
    "  b --> c[Inbox]",
    '  %% flow "Sign-up"',
    "  %%   1. (screen) a > b: Submit the form",
    "  %%   2. (email) b > c: Send the message",
  ].join("\n");

  it("Show colors the steps by kind, and each color has its word", async () => {
    const user = userEvent.setup();
    render(<DiagramCanvas source={KINDS} />);
    await user.selectOptions(screen.getByLabelText("Show"), "kind");
    const canvas = screen.getByTestId("diagram-canvas");
    // A step's kind names the box it arrives at: the form the person starts from reads
    // no kind, the server the form submits to reads "screen", the inbox "email".
    expect(canvas.querySelector('[data-canvas-box="a"] [data-show-word]')).toBeNull();
    expect(canvas.querySelector('[data-canvas-box="b"] [data-show-word="screen"]')).not.toBeNull();
    expect(canvas.querySelector('[data-canvas-box="c"] [data-show-word="email"]')).not.toBeNull();
  });

  it("a box only a step leaves reads no kind", async () => {
    const user = userEvent.setup();
    render(
      <DiagramCanvas
        source={[
          "flowchart LR",
          "  server[Server] --> inbox[Inbox]",
          '  %% flow "Notify"',
          "  %%   1. (email) server > inbox: Send the message",
        ].join("\n")}
      />,
    );
    await user.selectOptions(screen.getByLabelText("Show"), "kind");
    const canvas = screen.getByTestId("diagram-canvas");
    expect(canvas.querySelector('[data-canvas-box="server"] [data-show-word]')).toBeNull();
    expect(canvas.querySelector('[data-canvas-box="inbox"] [data-show-word="email"]')).not.toBeNull();
  });
});

describe("GRPH-3307 box shapes", () => {
  const SHAPED = [
    "flowchart LR",
    "  s([Start]) --> q{What should change?}",
    "  q -->|yes| db[(Specs)]",
    "  q -->|no| p[Plain step]",
  ].join("\n");

  const boxOf = (id: string) =>
    screen.getByTestId("diagram-canvas").querySelector(`[data-canvas-box="${id}"]`)!;

  function boundsOf(id: string) {
    const rect = boxOf(id).querySelector("rect")!;
    const at = (name: string) => Number(rect.getAttribute(name));
    return { x: at("x"), y: at("y"), w: at("width"), h: at("height") };
  }

  function endsOf(from: string, to: string) {
    const el = connections().find((c) => c.dataset.from === from && c.dataset.to === to)!;
    // The line is in the wire layer, ahead of every label, not inside the connection group.
    const d = connectionPath(el).getAttribute("d")!;
    const nums = d.match(/-?[\d.]+/g)!.map(Number);
    const pts: { x: number; y: number }[] = [];
    for (let i = 0; i + 1 < nums.length; i += 2) pts.push({ x: nums[i], y: nums[i + 1] });
    return { d, first: pts[0], last: pts[pts.length - 1] };
  }

  const near = (a: number, b: number) => Math.abs(a - b) < 0.011;

  function onDiamond(p: { x: number; y: number }, b: { x: number; y: number; w: number; h: number }) {
    return near(Math.abs(p.x - (b.x + b.w / 2)) / (b.w / 2) + Math.abs(p.y - (b.y + b.h / 2)) / (b.h / 2), 1);
  }

  function onCylinder(p: { x: number; y: number }, b: { x: number; y: number; w: number; h: number }) {
    const e = Math.min(10, b.h / 4);
    const cx = b.x + b.w / 2;
    if (p.y >= b.y + e - 0.011 && p.y <= b.y + b.h - e + 0.011) return near(p.x, b.x) || near(p.x, b.x + b.w);
    const yc = p.y < b.y + b.h / 2 ? b.y + e : b.y + b.h - e;
    return near(((p.x - cx) / (b.w / 2)) ** 2 + ((p.y - yc) / e) ** 2, 1);
  }

  it("a decision, a database and a start or end are each drawn unlike a plain step, without color", () => {
    render(<DiagramCanvas source={SHAPED} />);
    const plain = boxOf("p").querySelector("rect")!;
    expect(boxOf("p")).toHaveAttribute("data-shape", "rectangle");
    expect(plain.getAttribute("rx")).toBe("6");

    // The decision is a diamond whose corners sit on the midpoints of its box's sides.
    expect(boxOf("q")).toHaveAttribute("data-shape", "diamond");
    const diamond = boxOf("q").querySelector("polygon")!;
    const q = boundsOf("q");
    expect(diamond.getAttribute("points")).toBe(
      `${q.x + q.w / 2},${q.y} ${q.x + q.w},${q.y + q.h / 2} ${q.x + q.w / 2},${q.y + q.h} ${q.x},${q.y + q.h / 2}`,
    );
    // Same paint as the plain step: the difference is the geometry, not a color.
    expect(diamond.getAttribute("class")).toBe(plain.getAttribute("class"));
    expect(diamond.getAttribute("fill")).toBeNull();

    // The database is a cylinder: a path with elliptical caps, not a rectangle.
    expect(boxOf("db")).toHaveAttribute("data-shape", "cylinder");
    const cylinder = boxOf("db").querySelector("path")!;
    expect(cylinder.getAttribute("d")).toContain("A ");
    expect(boxOf("db").querySelector("rect")!.getAttribute("stroke")).toBe("none");

    // The start or end is a stadium: a rect rounded to half its height, past the step's 6.
    expect(boxOf("s")).toHaveAttribute("data-shape", "stadium");
    const s = boundsOf("s");
    expect(Number(boxOf("s").querySelector("rect")!.getAttribute("rx"))).toBe(s.h / 2);
  });

  it("the shape is part of each box's accessible name", () => {
    render(<DiagramCanvas source={SHAPED} />);
    expect(boxOf("q")).toHaveAttribute("aria-label", "What should change?, decision");
    expect(boxOf("db")).toHaveAttribute("aria-label", "Specs, database");
    expect(boxOf("s")).toHaveAttribute("aria-label", "Start, start or end");
    expect(boxOf("p")).toHaveAttribute("aria-label", "Plain step");
  });

  it("lines meet the edge of each shape, not the corner of its box", () => {
    render(<DiagramCanvas source={SHAPED} />);
    const q = boundsOf("q");
    const db = boundsOf("db");
    const p = boundsOf("p");
    const intoQ = endsOf("s", "q");
    expect(onDiamond(intoQ.last, q)).toBe(true);
    const intoDb = endsOf("q", "db");
    expect(onDiamond(intoDb.first, q)).toBe(true);
    expect(onCylinder(intoDb.last, db)).toBe(true);
    const intoP = endsOf("q", "p");
    expect(onDiamond(intoP.first, q)).toBe(true);
    // The plain step keeps its rectangle edge.
    expect(near(intoP.last.x, p.x)).toBe(true);
  });

  it("a self-loop on a decision stays a curve and meets the diamond at both ends", () => {
    render(<DiagramCanvas source={["flowchart LR", "  q{Again?} -->|no| q"].join("\n")} />);
    const q = boundsOf("q");
    const loop = endsOf("q", "q");
    expect(loop.d).toContain("C");
    expect(onDiamond(loop.first, q)).toBe(true);
    expect(onDiamond(loop.last, q)).toBe(true);
  });

  it("renaming a box on the canvas keeps its shape in the text", () => {
    const writes: string[] = [];
    render(<DiagramCanvas source={SHAPED} onSource={(next) => writes.push(next)} />);
    fireEvent.click(boxOf("q"));
    const input = screen.getByTestId("canvas-rename");
    fireEvent.focus(input);
    fireEvent.change(input, { target: { value: "What to change" } });
    fireEvent.blur(input);
    expect(writes.at(-1)).toContain("q{What to change}");
    expect(readCanvasDiagram(writes.at(-1)!)!.boxes.q).toMatchObject({ label: "What to change", shape: "diamond" });
    fireEvent.click(boxOf("db"));
    const dbInput = screen.getByTestId("canvas-rename");
    fireEvent.focus(dbInput);
    fireEvent.change(dbInput, { target: { value: "Specs store" } });
    fireEvent.blur(dbInput);
    expect(writes.at(-1)).toContain("db[(Specs store)]");
    expect(readCanvasDiagram(writes.at(-1)!)!.boxes.db.shape).toBe("cylinder");
  });
});

describe("GRPH-3362 the canvas opens at a readable size", () => {
  const chain = (direction: string, n: number) =>
    [
      `flowchart ${direction}`,
      ...Array.from({ length: n - 1 }, (_, i) => `  s${i}[Step ${i}] --> s${i + 1}[Step ${i + 1}]`),
    ].join("\n");

  const measure = (width: number) => {
    vi.spyOn(Element.prototype, "clientWidth", "get").mockReturnValue(width);
    vi.stubGlobal("innerHeight", 1000);
  };
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  /** What is on screen, in CSS pixels, worked out from the SVG the way a browser would. */
  function onScreen(columnWidth = 1100) {
    const svg = screen.getByLabelText("Diagram canvas") as unknown as SVGSVGElement;
    const [, , vw, vh] = svg.getAttribute("viewBox")!.split(" ").map(Number);
    const height = parseFloat(svg.style.height);
    const base = Math.min(columnWidth / vw, height / vh);
    const outer = svg.querySelector("g")!;
    const numbers = (el: Element) => el.getAttribute("transform")!.match(/-?[\d.]+(e-?\d+)?/g)!.map(Number);
    const [x, y, k] = numbers(outer);
    const [padX, padY] = numbers(outer.querySelector("g")!);
    const box = (id: string) => {
      const rect = svg.querySelector(`[data-canvas-box="${id}"] rect`)!;
      const at = (name: string) => Number(rect.getAttribute(name));
      return {
        left: base * (x + k * (at("x") + padX)),
        top: base * (y + k * (at("y") + padY)),
        right: base * (x + k * (at("x") + at("width") + padX)),
        bottom: base * (y + k * (at("y") + at("height") + padY)),
      };
    };
    const inside = (id: string) => {
      const at = box(id);
      return at.left >= -0.5 && at.top >= -0.5 && at.right <= columnWidth + 0.5 && at.bottom <= height + 0.5;
    };
    return { height, textPx: 12 * base * k, inside };
  }

  it.each([
    ["left-to-right, 12 boxes", "LR", 12],
    ["top-to-bottom, 11 boxes", "TD", 11],
    ["right-to-left, 12 boxes", "RL", 12],
    ["bottom-to-top, 11 boxes", "BT", 11],
  ])("opens %s at its start, at least 11px, with the overview map", (_, direction, n) => {
    measure(1100);
    render(<DiagramCanvas source={chain(direction, n)} />);
    const view = onScreen();
    expect(view.textPx).toBeGreaterThanOrEqual(11 - 1e-6);
    expect(view.inside("s0")).toBe(true);
    expect(view.inside(`s${n - 1}`)).toBe(false);
    expect(screen.getByTestId("canvas-overview")).toBeTruthy();
  });

  it("gives each diagram its own height, up to a limit", () => {
    measure(1100);
    const heights = [chain("LR", 3), chain("TD", 4), chain("TD", 30)].map((source) => {
      render(<DiagramCanvas source={source} />);
      const { height } = onScreen();
      cleanup();
      return height;
    });
    expect(heights).toEqual([180, 372, 640]);
  });

  it("shows the whole diagram when Fit is pressed", () => {
    measure(1100);
    render(<DiagramCanvas source={chain("LR", 12)} />);
    fireEvent.click(screen.getByRole("button", { name: "Fit" }));
    const view = onScreen();
    expect(view.inside("s0")).toBe(true);
    expect(view.inside("s11")).toBe(true);
    expect(screen.queryByTestId("canvas-overview")).toBeNull();
  });

  it("brings the current step of a chosen flow to a readable size", () => {
    measure(1100);
    const source = `${chain("LR", 12)}\n  %% flow "Late"\n  %%   1. s9 > s10: go\n  %%   2. s10 > s11: finish`;
    render(<DiagramCanvas source={source} />);
    fireEvent.click(screen.getByRole("button", { name: "Fit" }));
    expect(onScreen().textPx).toBeLessThan(11);
    fireEvent.change(screen.getByLabelText("Follow a flow"), { target: { value: "Late" } });
    let view = onScreen();
    expect(view.textPx).toBeGreaterThanOrEqual(11 - 1e-6);
    expect([view.inside("s9"), view.inside("s10")]).toEqual([true, true]);
    fireEvent.click(screen.getByRole("button", { name: "Next step" }));
    view = onScreen();
    expect([view.inside("s10"), view.inside("s11")]).toEqual([true, true]);
  });
});

describe("shape outlines can be seen (GRPH-3368)", () => {
  const CSS = readFileSync(join(dirname(fileURLToPath(import.meta.url)), "../../index.css"), "utf8");
  type Rgb = number[];

  /** `#rrggbb` or `rgb(r, g, b)`, whichever the style keeps. */
  function rgb(value: string): Rgb {
    if (value.startsWith("#")) return [1, 3, 5].map((i) => parseInt(value.slice(i, i + 2), 16));
    return value.match(/\d+/g)!.map(Number);
  }

  function token(name: string): Rgb {
    const hex = new RegExp(`--color-${name}:\\s*#([0-9a-fA-F]{6});`).exec(CSS)?.[1];
    if (!hex) throw new Error(`no hex token --color-${name} in index.css`);
    return rgb(`#${hex}`);
  }

  function luminance(color: Rgb): number {
    const [r, g, b] = color.map((v) => (v / 255 <= 0.04045 ? v / 255 / 12.92 : ((v / 255 + 0.055) / 1.055) ** 2.4));
    return 0.2126 * r! + 0.7152 * g! + 0.0722 * b!;
  }

  function contrast(a: Rgb, b: Rgb): number {
    const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
    return (hi! + 0.05) / (lo! + 0.05);
  }

  /** The token an element's `fill-*` or `stroke-*` class names. */
  function named(element: Element, prefix: "fill" | "stroke" | "bg"): Rgb {
    const name = new RegExp(`(?:^|\\s)${prefix}-([a-z0-9-]+)`).exec(element.getAttribute("class") ?? "")?.[1];
    if (!name) throw new Error(`no ${prefix}- class on ${element.outerHTML.slice(0, 120)}`);
    return token(name);
  }

  /** What an element's paint looks like over `behind`, its tint and fill opacity applied. */
  function painted(element: Element, behind: Rgb): Rgb {
    const tint = (element as SVGElement).style.fill;
    const color = tint ? rgb(tint) : named(element, "fill");
    const alpha = Number(element.getAttribute("fill-opacity") ?? 1);
    return color.map((v, i) => alpha * v + (1 - alpha) * behind[i]!);
  }

  const DRAWN = [
    "flowchart LR",
    '  subgraph g["Group"]',
    "    p[Plain step]",
    "    q{Decide?}",
    "    db[(Specs)]",
    "  end",
    "  o[Outside]",
    "  p --> q",
    "  q --> db",
  ].join("\n");

  function outlines(show: string) {
    render(<DiagramCanvas source={DRAWN} />);
    if (show) fireEvent.change(screen.getByLabelText("Show"), { target: { value: show } });
    const canvas = screen.getByTestId("diagram-canvas");
    const backdrop = named(canvas, "bg");
    const frame = canvas.querySelector('[data-canvas-group="g"] rect')!;
    const inside = painted(frame, backdrop);
    const shapes = ["p", "q", "db", "o"].map((id) => ({
      id,
      shape: canvas.querySelector(`[data-canvas-box="${id}"] :is(rect:not([stroke="none"]), polygon, path)`)!,
      behind: id === "o" ? backdrop : inside,
    }));
    return [{ id: "g", shape: frame, behind: backdrop }, ...shapes];
  }

  it.each(["", "group"])("every outline holds 3:1 against what is behind it (show: %j)", (show) => {
    for (const { id, shape, behind } of outlines(show)) {
      const line = named(shape, "stroke");
      expect(contrast(line, behind), `${id} against what is around it`).toBeGreaterThanOrEqual(3);
      expect(contrast(line, painted(shape, behind)), `${id} against its own fill`).toBeGreaterThanOrEqual(3);
    }
  });

  it("the Show tint paints, over the fill class", () => {
    const tinted = outlines("group").filter(({ shape }) => (shape as SVGElement).style.fill);
    expect(tinted.map(({ id }) => id)).toEqual(["g", "p", "q", "db", "o"]);
  });

  it("selected, followed and dimmed boxes differ from ordinary ones", () => {
    render(<DiagramCanvas source={DRAWN} />);
    const box = (id: string) => screen.getByTestId("diagram-canvas").querySelector(`[data-canvas-box="${id}"]`)!;
    const ordinary = named(box("o").querySelector("rect")!, "stroke");
    fireEvent.click(box("p"));
    const selected = box("p").querySelector("rect")!;
    // Selected: another hue and a wider line. Followed flow steps use the same paint.
    expect(named(selected, "stroke")).not.toEqual(ordinary);
    expect(Number(selected.getAttribute("stroke-width"))).toBeGreaterThan(
      Number(box("o").querySelector("rect")!.getAttribute("stroke-width")),
    );
    expect(box("o").getAttribute("opacity")).toBe("0.28");
  });
});

describe("GRPH-3461 security labels on the canvas", () => {
  const LABELLED = [
    "%% type: architecture",
    "flowchart LR",
    '  subgraph edge["Edge"]',
    "    browser[Browser]",
    "  end",
    "  api[API]",
    "  db[(DB)]",
    "  browser --> api",
    "  api --> db",
    "  %% boundary edge",
    "  %% data db: personal, credentials",
    "  %% link browser > api: auth=session, transit=tls",
  ].join("\n");

  it("draws a boundary group, data classes on a store, and auth and transit on a connection", () => {
    render(<DiagramCanvas source={LABELLED} />);
    const canvas = screen.getByTestId("diagram-canvas");
    const group = canvas.querySelector('[data-canvas-group="edge"]')!;
    expect(group).toHaveAttribute("data-boundary", "true");
    expect(group.querySelector("[data-boundary-word]")!.textContent).toBe("boundary");
    const store = canvas.querySelector('[data-canvas-box="db"]')!;
    expect(store).toHaveAttribute("data-data-classes", "personal,credentials");
    expect(store.querySelector("[data-data-word]")!.textContent).toBe("personal, credentials");
    const crossing = canvas.querySelector('[data-canvas-connection][data-from="browser"][data-to="api"]')!;
    expect(crossing).toHaveAttribute("data-link-auth", "session");
    expect(crossing).toHaveAttribute("data-link-transit", "tls");
    expect(crossing.querySelector("[data-security-label]")!.textContent).toBe("auth=session, transit=tls");
    const inside = canvas.querySelector('[data-canvas-connection][data-from="api"][data-to="db"]')!;
    expect(inside.querySelector("[data-security-label]")).toBeNull();
  });

  it("edits a boundary, a store's classes and a connection through the same text lines", () => {
    const writes: string[] = [];
    render(<DiagramCanvas source={LABELLED} onSource={(next) => writes.push(next)} />);
    fireEvent.click(screen.getByTestId("diagram-canvas").querySelector('[data-canvas-group="edge"] rect')!);
    fireEvent.click(screen.getByTestId("canvas-boundary"));
    expect(writes.at(-1)).not.toContain("%% boundary edge");

    fireEvent.click(screen.getByTestId("diagram-canvas").querySelector('[data-canvas-box="db"]')!);
    fireEvent.click(screen.getByLabelText("payment"));
    expect(writes.at(-1)).toContain("%% data db: personal, credentials, payment");

    fireEvent.click(screen.getByTestId("diagram-canvas").querySelector('[data-canvas-box="browser"]')!);
    fireEvent.change(screen.getByTestId("canvas-link-auth-browser-api"), { target: { value: "none" } });
    expect(writes.at(-1)).toContain("%% link browser > api: auth=none, transit=tls");
  });
});

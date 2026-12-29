/** GRPH-3255 — a freeform board read as notes, named sections and drawing. Notes drag in
 *  the reader; a caller that owns the document text saves the position through `onMove`
 *  (GRPH-3256). A section opens to fill the view and can start a flow. The dispatch test
 *  renders `Markdown` itself. */

import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { BoardReader } from "@/features/canvas/BoardReader";
import { moveNote } from "@/lib/canvas";
import { Markdown, type SketchScene } from "@/lib/markdown";

vi.mock("@/lib/queries", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/queries")>();
  return {
    ...actual,
    useStartFlow: () => ({ mutateAsync: vi.fn(), isPending: false }),
  };
});

afterEach(() => cleanup());

const SCENE: SketchScene = {
  shapes: [
    { id: "big", kind: "rectangle", x: 0, y: 0, w: 400, h: 300, label: "Board", style: {} },
    { id: "sec", kind: "rectangle", x: 10, y: 10, w: 200, h: 100, label: "Onboarding", style: {} },
    { id: "t1", kind: "text", x: 20, y: 20, w: 80, h: 20, label: "Welcome", style: {} },
    { id: "t2", kind: "text", x: 250, y: 20, w: 80, h: 20, label: "Loose", style: {} },
    { id: "e1", kind: "ellipse", x: 250, y: 80, w: 40, h: 30, label: "", style: {} },
    { id: "f1", kind: "freehand", x: 0, y: 0, w: 5, h: 5, label: "", style: {} },
  ],
  arrows: [],
};

function drawnIds(): string[] {
  return [...screen.getByTestId("board-reader").querySelectorAll("[data-shape-id]")]
    .map((el) => el.getAttribute("data-shape-id")!);
}

describe("GRPH-3255: a board's sections and notes", () => {
  it("a section opens to fill the view with only what it holds; Back restores the board", () => {
    render(<BoardReader scene={SCENE} />);
    expect(drawnIds().sort()).toEqual(["big", "e1", "f1", "sec", "t1", "t2"]);

    fireEvent.click(screen.getByRole("button", { name: "Open Onboarding" }));
    expect(screen.getByTestId("board-open-name").textContent).toBe("Onboarding");
    expect(drawnIds().sort()).toEqual(["sec", "t1"]);

    fireEvent.click(screen.getByTestId("board-back"));
    expect(drawnIds().sort()).toEqual(["big", "e1", "f1", "sec", "t1", "t2"]);
  });

  it("a note drag moves it in the reader without writing the text", () => {
    const { container } = render(<BoardReader scene={SCENE} />);
    const note = container.querySelector('[data-shape-id="t1"]')!;
    const text = container.querySelector('[data-shape-id="t1"] text')!;
    expect(text.getAttribute("x")).toBe("60"); // 20 + 80/2, as written

    fireEvent.pointerDown(note, { clientX: 0, clientY: 0, pointerId: 1 });
    fireEvent.pointerMove(note, { clientX: 25, clientY: 4, pointerId: 1 });
    fireEvent.pointerUp(note, { clientX: 25, clientY: 4, pointerId: 1 });

    const moved = container.querySelector('[data-shape-id="t1"] text')!;
    expect(moved.getAttribute("x")).toBe("85"); // 45 + 80/2, dragged in the reader alone
    expect(moved.getAttribute("y")).toBe("34"); // 24 + 20/2
    // The scene the reader was handed is untouched: positions are not saved here.
    expect(SCENE.shapes.find((s) => s.id === "t1")).toMatchObject({ x: 20, y: 20 });
  });

  it("the reader draws no resize handle on any shape", () => {
    render(<BoardReader scene={SCENE} />);
    expect(screen.queryAllByTestId("sketch-resize")).toEqual([]);
  });

  it("only notes drag; a section, an ellipse and drawing stay put", () => {
    const { container } = render(<BoardReader scene={SCENE} />);
    const drag = (id: string) => {
      const el = container.querySelector(`[data-shape-id="${id}"]`)!;
      fireEvent.pointerDown(el, { clientX: 0, clientY: 0, pointerId: 1 });
      fireEvent.pointerMove(el, { clientX: 25, clientY: 4, pointerId: 1 });
      fireEvent.pointerUp(el, { clientX: 25, clientY: 4, pointerId: 1 });
    };
    const section = container.querySelector('[data-shape-id="sec"] rect')!;
    const ellipse = container.querySelector('[data-shape-id="e1"] ellipse')!;
    const drawing = container.querySelector('[data-shape-id="f1"] path')!;
    const note = container.querySelector('[data-shape-id="t1"] text')!;
    expect(section.getAttribute("x")).toBe("10");
    expect(ellipse.getAttribute("cx")).toBe("270"); // 250 + 40/2
    expect(drawing.getAttribute("d")!.startsWith("M 0.4 ")).toBe(true);
    expect(note.getAttribute("x")).toBe("60");

    drag("sec");
    drag("e1");
    drag("f1");
    expect(container.querySelector('[data-shape-id="sec"] rect')!.getAttribute("x")).toBe("10");
    expect(container.querySelector('[data-shape-id="e1"] ellipse')!.getAttribute("cx")).toBe("270");
    expect(container.querySelector('[data-shape-id="f1"] path')!.getAttribute("d")!.startsWith("M 0.4 ")).toBe(true);
    // The note that sat in the section is still where it was written.
    expect(container.querySelector('[data-shape-id="t1"] text')!.getAttribute("x")).toBe("60");

    drag("t1");
    expect(container.querySelector('[data-shape-id="t1"] text')!.getAttribute("x")).toBe("85");
  });

  it("an open section offers to start a flow when the reader knows its document", () => {
    const { unmount } = render(<BoardReader scene={SCENE} flowSource={{ projectId: "P1", docId: "DOC-1" }} />);
    expect(screen.queryByTestId("start-flow")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Open Onboarding" }));
    expect(screen.getByTestId("start-flow")).toBeTruthy();
    expect(screen.getByTestId("start-flow-kind").getAttribute("aria-label")).toBe("Diagram kind from Onboarding");
    unmount();

    render(<BoardReader scene={SCENE} />);
    fireEvent.click(screen.getByRole("button", { name: "Open Onboarding" }));
    expect(screen.queryByTestId("start-flow")).toBeNull();
  });

  it("a board with no named sections still draws its shapes", () => {
    const scene: SketchScene = { shapes: [SCENE.shapes.find((s) => s.id === "f1")!], arrows: [] };
    render(<BoardReader scene={scene} />);
    expect(screen.queryByTestId("board-sections")).toBeNull();
    expect(drawnIds()).toEqual(["f1"]);
  });
});

describe("GRPH-3256: a drag writes through when the caller owns the text", () => {
  const drag = (el: Element) => {
    fireEvent.pointerDown(el, { clientX: 0, clientY: 0, pointerId: 1 });
    fireEvent.pointerMove(el, { clientX: 25, clientY: 4, pointerId: 1 });
    fireEvent.pointerUp(el, { clientX: 25, clientY: 4, pointerId: 1 });
  };

  it("onMove receives the note's new position; the text stays the source until the caller writes it", () => {
    const onMove = vi.fn();
    const { container } = render(<BoardReader scene={SCENE} onMove={onMove} />);
    drag(container.querySelector('[data-shape-id="t1"]')!);
    expect(onMove).toHaveBeenCalledWith("t1", 45, 24);
    // No reader-local copy: until the caller writes the text and hands back the moved
    // scene, the drawing stays where the text says.
    expect(container.querySelector('[data-shape-id="t1"] text')!.getAttribute("x")).toBe("60");
  });

  it("the moved scene the caller writes back draws the note where it was left", () => {
    const { container, rerender } = render(<BoardReader scene={SCENE} onMove={vi.fn()} />);
    drag(container.querySelector('[data-shape-id="t1"]')!);
    rerender(<BoardReader scene={moveNote(SCENE, "t1", 45, 24)} onMove={vi.fn()} />);
    const text = container.querySelector('[data-shape-id="t1"] text')!;
    expect(text.getAttribute("x")).toBe("85"); // 45 + 80/2
    expect(text.getAttribute("y")).toBe("34"); // 24 + 20/2
  });

  it("only notes write through; a section, an ellipse and drawing call nothing", () => {
    const onMove = vi.fn();
    const { container } = render(<BoardReader scene={SCENE} onMove={onMove} />);
    drag(container.querySelector('[data-shape-id="sec"]')!);
    drag(container.querySelector('[data-shape-id="e1"]')!);
    drag(container.querySelector('[data-shape-id="f1"]')!);
    expect(onMove).not.toHaveBeenCalled();
  });
});

describe("GRPH-3255: the fence reaches the reader", () => {
  it("Markdown draws a read-only sketch fence with the board reader", () => {
    render(<Markdown source={"```sketch\n" + JSON.stringify(SCENE) + "\n```"} />);
    expect(screen.getByTestId("board-reader")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Open Onboarding" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Open Onboarding" }));
    expect(drawnIds().sort()).toEqual(["sec", "t1"]);
  });

  it("Markdown passes its flow source down to the open section's start control", () => {
    render(
      <Markdown
        source={"```sketch\n" + JSON.stringify(SCENE) + "\n```"}
        flowSource={{ projectId: "P1", docId: "DOC-1" }}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Open Onboarding" }));
    expect(screen.getByTestId("start-flow")).toBeTruthy();
  });
});

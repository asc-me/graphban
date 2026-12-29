/** GRPH-3255 — a freeform board read as notes, named sections and drawing. A section is a
 *  labelled rectangle; a note belongs to the smallest section that holds its centre. */

import { describe, expect, it } from "vitest";

import { moveNote, readBoard, sectionHolds, sectionScene } from "@/lib/canvas";
import type { SketchScene } from "@/lib/markdown";

const SCENE: SketchScene = {
  shapes: [
    { id: "big", kind: "rectangle", x: 0, y: 0, w: 400, h: 300, label: "Board", style: {} },
    { id: "sec", kind: "rectangle", x: 10, y: 10, w: 200, h: 100, label: "Onboarding", style: {} },
    { id: "t1", kind: "text", x: 20, y: 20, w: 80, h: 20, label: "Welcome", style: {} },
    { id: "t2", kind: "text", x: 250, y: 20, w: 80, h: 20, label: "Loose", style: {} },
    { id: "f1", kind: "freehand", x: 0, y: 0, w: 5, h: 5, label: "", style: {} },
    { id: "r2", kind: "rectangle", x: 300, y: 200, w: 50, h: 50, label: "", style: {} },
  ],
  arrows: [{ from: "t1", to: "t2" }, { from: "t1", to: "sec" }],
};

describe("readBoard", () => {
  it("labelled rectangles are sections, text shapes are notes, everything else is drawing", () => {
    const board = readBoard(SCENE);
    expect(board.sections.map((s) => s.id)).toEqual(["big", "sec"]);
    expect(board.notes.map((n) => n.id)).toEqual(["t1", "t2"]);
    expect(board.drawing.map((s) => s.id)).toEqual(["f1", "r2"]);
  });

  it("a note belongs to the smallest section that holds its centre", () => {
    const board = readBoard(SCENE);
    // t1's centre (60, 30) sits in both Board and Onboarding; Onboarding is smaller.
    expect(board.notes.find((n) => n.id === "t1")!.section).toBe("sec");
    // t2's centre (290, 30) sits only in Board.
    expect(board.notes.find((n) => n.id === "t2")!.section).toBe("big");
  });

  it("a note outside every section is free, and an unlabelled rectangle is not a section", () => {
    const scene: SketchScene = {
      shapes: [
        { id: "r", kind: "rectangle", x: 0, y: 0, w: 100, h: 100, label: "  ", style: {} },
        { id: "t", kind: "text", x: 500, y: 500, w: 80, h: 20, label: "Free", style: {} },
      ],
      arrows: [],
    };
    const board = readBoard(scene);
    expect(board.sections).toEqual([]);
    expect(board.notes[0].section).toBeNull();
    expect(board.drawing.map((s) => s.id)).toEqual(["r"]);
  });
});

describe("sectionHolds and sectionScene", () => {
  it("holds a shape whose centre is on the section's edge", () => {
    const board = readBoard(SCENE);
    const sec = board.sections.find((s) => s.id === "sec")!;
    const edge: SketchScene["shapes"][number] = {
      id: "e", kind: "text", x: 170, y: 100, w: 80, h: 20, label: "Edge", style: {},
    };
    // centre (210, 110) — the section's right-bottom corner (210, 110).
    expect(sectionHolds(sec, edge)).toBe(true);
    expect(sectionHolds(sec, { ...edge, x: 171 })).toBe(false);
  });

  it("opening a section keeps its own rectangle, the shapes it holds, and arrows between them", () => {
    const board = readBoard(SCENE);
    const sec = board.sections.find((s) => s.id === "sec")!;
    const opened = sectionScene(SCENE, sec);
    expect(opened.shapes.map((s) => s.id)).toEqual(["sec", "t1"]);
    // t1 -> t2 loses its far end; t1 -> sec keeps both.
    expect(opened.arrows).toEqual([{ from: "t1", to: "sec" }]);
  });
});

describe("moveNote", () => {
  it("moves one note and leaves the original scene untouched", () => {
    const moved = moveNote(SCENE, "t1", 45, 24);
    expect(moved.shapes.find((s) => s.id === "t1")).toMatchObject({ x: 45, y: 24 });
    expect(moved.shapes.find((s) => s.id === "t2")).toMatchObject({ x: 250, y: 20 });
    expect(SCENE.shapes.find((s) => s.id === "t1")).toMatchObject({ x: 20, y: 20 });
    expect(moved.arrows).toEqual(SCENE.arrows);
  });
});

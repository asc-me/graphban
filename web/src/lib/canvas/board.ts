/** GRPH-3255 — a freeform board read as notes, named sections and drawing, and nothing
 *  else in the first version. A section is a rectangle that carries a label; a note is a
 *  text shape, and it belongs to the smallest section whose bounds hold its centre.
 *  Everything else — freehand, ellipses, diamonds, unlabeled rectangles — is drawing.
 *  Positions are not saved here (GRPH-3256 owns persistence); the text stays the source. */

import type { SketchScene, SketchShape } from "@/lib/markdown";

export interface BoardSection {
  id: string;
  label: string;
  x: number;
  y: number;
  w: number;
  h: number;
}

export interface BoardNote {
  id: string;
  label: string;
  x: number;
  y: number;
  w: number;
  h: number;
  /** The section the note sits in, or null for a free note. */
  section: string | null;
}

export interface Board {
  sections: BoardSection[];
  notes: BoardNote[];
  drawing: SketchShape[];
}

function centre(shape: SketchShape): { x: number; y: number } {
  return { x: shape.x + shape.w / 2, y: shape.y + shape.h / 2 };
}

/** True when the section's bounds hold the shape's centre. */
export function sectionHolds(section: BoardSection, shape: SketchShape): boolean {
  const c = centre(shape);
  return (
    c.x >= section.x && c.x <= section.x + section.w &&
    c.y >= section.y && c.y <= section.y + section.h
  );
}

export function readBoard(scene: SketchScene): Board {
  const sections: BoardSection[] = scene.shapes
    .filter((s) => s.kind === "rectangle" && s.label.trim() !== "")
    .map((s) => ({ id: s.id, label: s.label.trim(), x: s.x, y: s.y, w: s.w, h: s.h }));
  const notes: BoardNote[] = scene.shapes
    .filter((s) => s.kind === "text")
    .map((s) => {
      const containing = sections.filter((sec) => sectionHolds(sec, s));
      const smallest = containing.length
        ? containing.reduce((a, b) => (a.w * a.h <= b.w * b.h ? a : b))
        : null;
      return { id: s.id, label: s.label, x: s.x, y: s.y, w: s.w, h: s.h, section: smallest?.id ?? null };
    });
  const taken = new Set([...sections.map((s) => s.id), ...notes.map((n) => n.id)]);
  const drawing = scene.shapes.filter((s) => !taken.has(s.id));
  return { sections, notes, drawing };
}

/** The scene a section opens to fill the view: the section's own rectangle and every
 *  shape whose centre it holds, with the arrows between kept shapes. The caller draws
 *  this scene alone, so its bounds are the view. */
export function sectionScene(scene: SketchScene, section: BoardSection): SketchScene {
  const kept = scene.shapes.filter((s) => s.id === section.id || sectionHolds(section, s));
  const ids = new Set(kept.map((s) => s.id));
  return { shapes: kept, arrows: scene.arrows.filter((a) => ids.has(a.from) && ids.has(a.to)) };
}

/** A note moved by a drag. Where the position lives is the caller's: written into the
 *  sketch text through `onMove` (GRPH-3256), or kept in the reader's state alone. */
export function moveNote(scene: SketchScene, id: string, x: number, y: number): SketchScene {
  return {
    ...scene,
    shapes: scene.shapes.map((s) => (s.id === id ? { ...s, x, y } : s)),
  };
}

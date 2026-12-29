/** The shape a box keeps from the text: how it is drawn, and where a line meets its edge. */

import type { CanvasShape } from "./read";
import { pathFromPoints, pointsFromPath, type LaidBox, type Point } from "./route";

/** The word a reader hears beside the label, so the shape does not depend on sight or color. */
export const SHAPE_WORDS: Record<CanvasShape, string> = {
  rectangle: "step",
  rounded: "rounded",
  stadium: "start or end",
  subroutine: "subroutine",
  cylinder: "database",
  circle: "circle",
  diamond: "decision",
  hexagon: "hexagon",
  flag: "flag",
};

export type ShapeOutline =
  | { tag: "rect"; rx: number; inset?: number }
  | { tag: "ellipse"; cx: number; cy: number; rx: number; ry: number }
  | { tag: "polygon"; points: string }
  | { tag: "path"; d: string };

/** The hexagon's slanted sides run half the box's height in, never past a quarter of its width. */
function hexInset(box: LaidBox): number {
  return Math.min(box.h / 2, box.w / 4);
}

/** The flag's notch points into the box from its left edge. */
function flagInset(box: LaidBox): number {
  return Math.min(12, box.w / 4);
}

/** The cylinder's cap height: an ellipse at the top and the bottom of the body. */
function capHeight(box: LaidBox): number {
  return Math.min(10, box.h / 4);
}

function cornerRadius(shape: CanvasShape, box: LaidBox): number {
  return shape === "stadium" ? Math.min(box.h / 2, box.w / 2) : Math.min(16, box.h / 2, box.w / 2);
}

/** The outline drawn inside the box's laid-out rectangle. A plain step keeps the rect itself. */
export function outlineOf(shape: CanvasShape, box: LaidBox): ShapeOutline {
  const { x, y, w, h } = box;
  const cx = x + w / 2;
  const cy = y + h / 2;
  switch (shape) {
    case "rounded":
    case "stadium":
      return { tag: "rect", rx: cornerRadius(shape, box) };
    case "subroutine":
      return { tag: "rect", rx: 6, inset: 8 };
    case "circle":
      return { tag: "ellipse", cx, cy, rx: w / 2, ry: h / 2 };
    case "diamond":
      return { tag: "polygon", points: `${cx},${y} ${x + w},${cy} ${cx},${y + h} ${x},${cy}` };
    case "hexagon": {
      const q = hexInset(box);
      return {
        tag: "polygon",
        points: `${x + q},${y} ${x + w - q},${y} ${x + w},${cy} ${x + w - q},${y + h} ${x + q},${y + h} ${x},${cy}`,
      };
    }
    case "flag": {
      const q = flagInset(box);
      return { tag: "polygon", points: `${x},${y} ${x + w},${y} ${x + w},${y + h} ${x},${y + h} ${x + q},${cy}` };
    }
    case "cylinder": {
      const e = capHeight(box);
      const rx = w / 2;
      // The body with its bottom cap, then the full top ellipse so the rim reads as a lid.
      const d =
        `M ${x} ${y + e} A ${rx} ${e} 0 0 1 ${x + w} ${y + e} L ${x + w} ${y + h - e} ` +
        `A ${rx} ${e} 0 0 1 ${x} ${y + h - e} Z ` +
        `M ${x} ${y + e} A ${rx} ${e} 0 0 0 ${x + w} ${y + e} A ${rx} ${e} 0 0 0 ${x} ${y + e}`;
      return { tag: "path", d };
    }
    default:
      return { tag: "rect", rx: 6 };
  }
}

/**
 * Where the shape's edge sits on the inward line from a port on the box's rectangle.
 * Ports leave perpendicular to the side they sit on, so moving the endpoint along that
 * line lands it on the outline without bending the route.
 */
export function meetEdge(shape: CanvasShape, box: LaidBox, p: Point): Point {
  if (shape === "rectangle" || shape === "subroutine") return p;
  const { x, y, w, h } = box;
  const cx = x + w / 2;
  const cy = y + h / 2;
  const eps = 0.01;
  const side =
    Math.abs(p.x - x) < eps ? "left"
    : Math.abs(p.x - (x + w)) < eps ? "right"
    : Math.abs(p.y - y) < eps ? "top"
    : Math.abs(p.y - (y + h)) < eps ? "bottom"
    : null;
  if (side === null) return p;
  const horizontal = side === "left" || side === "right";
  const sign = side === "left" || side === "top" ? -1 : 1;

  switch (shape) {
    case "diamond": {
      const t = horizontal ? 1 - Math.abs(p.y - cy) / (h / 2) : 1 - Math.abs(p.x - cx) / (w / 2);
      const reach = Math.max(0, t);
      return horizontal
        ? { x: cx + sign * (w / 2) * reach, y: p.y }
        : { x: p.x, y: cy + sign * (h / 2) * reach };
    }
    case "circle": {
      const t = horizontal ? (p.y - cy) / (h / 2) : (p.x - cx) / (w / 2);
      const reach = Math.sqrt(Math.max(0, 1 - t * t));
      return horizontal
        ? { x: cx + sign * (w / 2) * reach, y: p.y }
        : { x: p.x, y: cy + sign * (h / 2) * reach };
    }
    case "hexagon": {
      const q = hexInset(box);
      if (horizontal) {
        const inset = q * Math.min(1, Math.abs(p.y - cy) / (h / 2));
        return { x: (side === "left" ? x : x + w) - sign * inset, y: p.y };
      }
      if (p.x >= x + q && p.x <= x + w - q) return p;
      const inset = (p.x < cx ? x + q - p.x : p.x - (x + w - q)) * ((h / 2) / q);
      return { x: p.x, y: (side === "top" ? y : y + h) - sign * inset };
    }
    case "rounded":
    case "stadium": {
      const r = cornerRadius(shape, box);
      if (horizontal) {
        if (p.y >= y + r && p.y <= y + h - r) return p;
        const yc = p.y < cy ? y + r : y + h - r;
        const dx = Math.sqrt(Math.max(0, r * r - (p.y - yc) * (p.y - yc)));
        return { x: (side === "left" ? x + r : x + w - r) + sign * dx, y: p.y };
      }
      if (p.x >= x + r && p.x <= x + w - r) return p;
      const xc = p.x < cx ? x + r : x + w - r;
      const dy = Math.sqrt(Math.max(0, r * r - (p.x - xc) * (p.x - xc)));
      return { x: p.x, y: (side === "top" ? y + r : y + h - r) + sign * dy };
    }
    case "cylinder": {
      const e = capHeight(box);
      const rx = w / 2;
      if (!horizontal) {
        const t = (p.x - cx) / rx;
        const dy = e * Math.sqrt(Math.max(0, 1 - t * t));
        return { x: p.x, y: (side === "top" ? y + e : y + h - e) + sign * dy };
      }
      if (p.y >= y + e && p.y <= y + h - e) return p;
      const yc = p.y < cy ? y + e : y + h - e;
      const t = (p.y - yc) / e;
      const dx = rx * Math.sqrt(Math.max(0, 1 - t * t));
      return { x: cx + sign * dx, y: p.y };
    }
    case "flag": {
      if (side !== "left") return p;
      const q = flagInset(box);
      const inset = q * (1 - Math.min(1, Math.abs(p.y - cy) / (h / 2)));
      return { x: x + inset, y: p.y };
    }
    default:
      return p;
  }
}

/**
 * The drawn path with its ends moved from the boxes' rectangles onto their shapes.
 * A self-loop is the one cubic path (its two middle points are control points); every
 * other route is orthogonal, and only its first and last points move.
 */
export function pathMeetingShapes(
  d: string,
  from: { shape: CanvasShape; box: LaidBox } | null,
  to: { shape: CanvasShape; box: LaidBox } | null,
): string {
  const shaped = (end: { shape: CanvasShape } | null): boolean =>
    end !== null && end.shape !== "rectangle" && end.shape !== "subroutine";
  if (!shaped(from) && !shaped(to)) return d;
  const points = pointsFromPath(d);
  if (points.length < 2) return d;
  const first = from ? meetEdge(from.shape, from.box, points[0]) : points[0];
  const last = to ? meetEdge(to.shape, to.box, points[points.length - 1]) : points[points.length - 1];
  if (d.includes("C")) {
    const [, c1, c2] = points;
    return `M ${first.x} ${first.y} C ${c1.x} ${c1.y} ${c2.x} ${c2.y} ${last.x} ${last.y}`;
  }
  return pathFromPoints([first, ...points.slice(1, -1), last]);
}
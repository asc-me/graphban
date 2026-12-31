import { useEffect, useState } from "react";

import { modelVendor, UNDECLARED } from "@/lib/modelFamily";

/**
 * Agent Face shapes (PRD-144, Kit components and Bot theme). Shape names the model family —
 * the line of models one vendor ships (Claude, GPT, Gemini, …) — so two faces of one family
 * read alike before their colour does. Nothing here paints a colour: callers fill with a token.
 *
 * `SHAPES` is the one registry. Adding a shape is one entry here; Agent Face draws whatever
 * the registry holds and needs no change. Paths are drawn in a 20×20 box.
 */
export interface FaceShapeDef {
  /** The shape's name as a theme list shows it. */
  label: string;
  /** SVG path data in a 20×20 viewBox. */
  path: string;
  /** Where the left eye's corner sits, if the default spot would fall outside the shape. */
  eyes?: EyeSpot;
}

/** The left eye's top-left corner in the 20×20 box; the right eye mirrors it. */
export interface EyeSpot {
  x: number;
  y: number;
}

export const EYE_W = 3;
export const EYE_H = 4.6;
const DEFAULT_EYES: EyeSpot = { x: 5.4, y: 6.2 };
/** The undeclared mark is a ring, so its eyes sit small inside the hole. */
const UNDECLARED_EYES = { x: 7.6, y: 8.2, w: 1.4, h: 3 };

/** The two eyes a face of this shape draws, as rectangles. */
export function eyeRects(shape: string): { x: number; y: number; w: number; h: number }[] {
  const def = (SHAPES as Record<string, FaceShapeDef>)[shape];
  const e = def ? { ...(def.eyes ?? DEFAULT_EYES), w: EYE_W, h: EYE_H } : UNDECLARED_EYES;
  return [e, { ...e, x: 20 - e.x - e.w }];
}

export const SHAPES = {
  square: { label: "Square", path: "M2 2h16v16H2z" },
  circle: { label: "Circle", path: "M10 1a9 9 0 1 0 0 18a9 9 0 1 0 0-18z" },
  diamond: { label: "Diamond", path: "M10 0.5L19.5 10L10 19.5L0.5 10z" },
  hex: { label: "Hex", path: "M10 1L18 5.5v9L10 19L2 14.5v-9z" },
  triangle: { label: "Triangle", path: "M10 1.5L19 18H1z", eyes: { x: 6.2, y: 10.8 } },
  pentagon: { label: "Pentagon", path: "M10 1L19 7.6L15.6 18H4.4L1 7.6z" },
  star: {
    label: "Star",
    path: "M10 1L12.4 7.3L19.1 7.6L13.9 11.9L15.6 18.4L10 14.7L4.4 18.4L6.1 11.9L0.9 7.6L7.6 7.3z",
    eyes: { x: 6.2, y: 7.7 },
  },
} satisfies Record<string, FaceShapeDef>;

export type FaceShape = keyof typeof SHAPES;

/** Every registered shape, in registry order — what a theme's shape list offers. */
export const FACE_SHAPES = Object.keys(SHAPES) as FaceShape[];

/** What a vendor with no entry of its own draws: "every other vendor a hex". */
export const OTHER_VENDOR_SHAPE: FaceShape = "hex";

/**
 * The default shape per vendor, keyed by `modelVendor()`'s names: Claude is a square, GPT and
 * Cursor a circle, Gemini a diamond, and every other vendor a hex. Each vendor behind
 * `canonical_vendor()` (`VENDOR_BY_HARNESS`) is its own entry, so a theme can give Grok,
 * Qwen, DeepSeek or gbagent a shape of its own.
 */
export const DEFAULT_SHAPE_BY_VENDOR: Record<string, FaceShape> = {
  Anthropic: "square",
  OpenAI: "circle",
  Cursor: "circle",
  Google: "diamond",
  xAI: OTHER_VENDOR_SHAPE,
  Alibaba: OTHER_VENDOR_SHAPE,
  DeepSeek: OTHER_VENDOR_SHAPE,
  Graphban: OTHER_VENDOR_SHAPE,
};

/**
 * What an agent that declared neither vendor nor model draws. It is not a registry shape and
 * no theme offers it: a missing field is not a vendor, so it does not borrow a vendor's hex.
 */
export const UNDECLARED_SHAPE = "undeclared";
export const UNDECLARED_PATH =
  "M10 1a9 9 0 1 0 0 18a9 9 0 1 0 0-18zM10 5a5 5 0 1 1 0 10a5 5 0 1 1 0-10z";

/** The default shape for a `vendor : model` pair; `undeclared` when the pair names nothing. */
export function faceShape(vendor: string, model: string): FaceShape | typeof UNDECLARED_SHAPE {
  const company = modelVendor(vendor, model);
  if (company === UNDECLARED) return UNDECLARED_SHAPE;
  return DEFAULT_SHAPE_BY_VENDOR[company] ?? OTHER_VENDOR_SHAPE;
}

/** Path data for a shape name: a registry entry, else the undeclared mark. */
export function shapePath(shape: string): string {
  return (SHAPES as Record<string, FaceShapeDef>)[shape]?.path ?? UNDECLARED_PATH;
}

export const FACE_MIN = 10;
export const FACE_MAX = 40;

/** Faces are drawn from 10 to 40 px; anything else is clamped into that range. */
export function clampFaceSize(size: number | undefined): number {
  if (size === undefined || !Number.isFinite(size)) return 16;
  return Math.min(FACE_MAX, Math.max(FACE_MIN, Math.round(size)));
}

const REDUCED = "(prefers-reduced-motion: reduce)";

function reducedNow(): boolean {
  return typeof window !== "undefined" && typeof window.matchMedia === "function"
    ? window.matchMedia(REDUCED).matches
    : false;
}

/**
 * True while the user asks for less motion. Kit components drop their animation class
 * when it is, and `kit.css` stops the same classes under the media query as well.
 */
export function useReducedMotion(): boolean {
  const [reduced, setReduced] = useState(reducedNow);
  useEffect(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") return;
    const mq = window.matchMedia(REDUCED);
    const on = () => setReduced(mq.matches);
    on();
    mq.addEventListener?.("change", on);
    return () => mq.removeEventListener?.("change", on);
  }, []);
  return reduced;
}

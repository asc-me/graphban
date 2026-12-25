import { useEffect, useState } from "react";

import { modelVendor, UNDECLARED } from "@/lib/modelFamily";

/**
 * Agent Face shapes (PRD-144, Kit components). Shape names the model family — the line of
 * models a vendor ships — so two faces of one family read alike before their colour does.
 * Paths are drawn in a 20×20 box. Nothing here paints a colour: callers fill with a token.
 */
export type FaceShape =
  | "circle"
  | "square"
  | "diamond"
  | "hexagon"
  | "triangle"
  | "pentagon"
  | "octagon"
  | "squircle"
  | "drop"
  | "shield"
  | "ring";

export const SHAPE_BY_VENDOR: Record<string, FaceShape> = {
  Anthropic: "circle",
  OpenAI: "square",
  xAI: "diamond",
  Google: "hexagon",
  Alibaba: "triangle",
  DeepSeek: "pentagon",
  Cursor: "squircle",
  Meta: "octagon",
  Mistral: "drop",
  Graphban: "shield",
  [UNDECLARED]: "ring",
};

/** The shape for a `vendor : model` pair. A family with no shape of its own reads as undeclared. */
export function faceShape(vendor: string, model: string): FaceShape {
  return SHAPE_BY_VENDOR[modelVendor(vendor, model)] ?? "ring";
}

/** SVG path data for each shape, in a 20×20 viewBox. */
export const SHAPE_PATH: Record<FaceShape, string> = {
  circle: "M10 1a9 9 0 1 0 0 18a9 9 0 1 0 0-18z",
  square: "M2 2h16v16H2z",
  diamond: "M10 0.5L19.5 10L10 19.5L0.5 10z",
  hexagon: "M10 1L18 5.5v9L10 19L2 14.5v-9z",
  triangle: "M10 1.5L19 18H1z",
  pentagon: "M10 1L19 7.6L15.6 18H4.4L1 7.6z",
  octagon: "M6.3 1h7.4L19 6.3v7.4L13.7 19H6.3L1 13.7V6.3z",
  squircle: "M10 1C17 1 19 3 19 10S17 19 10 19S1 17 1 10S3 1 10 1z",
  drop: "M10 1C10 1 18 9 18 13a8 6 0 0 1-16 0C2 9 10 1 10 1z",
  shield: "M10 1L18 4v6c0 4.5-3.5 7.8-8 9c-4.5-1.2-8-4.5-8-9V4z",
  ring: "M10 1a9 9 0 1 0 0 18a9 9 0 1 0 0-18zM10 5a5 5 0 1 1 0 10a5 5 0 1 1 0-10z",
};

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

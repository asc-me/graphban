import { useCallback, useEffect, useState } from "react";

import { ISSUE_COLOR, type IssueType } from "@/components/kit/AgentFace";
import {
  DEFAULT_SHAPE_BY_VENDOR,
  type FaceShape,
  faceShape,
  OTHER_VENDOR_SHAPE,
  SHAPES,
  UNDECLARED_SHAPE,
} from "@/components/kit/shapes";
import { FACE_BY_VENDOR, faceColor, modelVendor, VENDOR_BY_HARNESS } from "@/lib/modelFamily";

/**
 * Bot theme (PRD-144, "Bot theme"). A user chooses what a face's shape shows and what its
 * colour shows — the model or the issue type — and can give each model family and each issue
 * type any registry shape and any colour from `THEME_COLORS`.
 *
 * The theme lives in this browser's localStorage only; it does not follow the user to another
 * device. Nothing is sent to the server.
 *
 * Shapes are read from the `SHAPES` registry at call time, never from a list copied at load:
 * a shape added to the registry is offered and drawn with no change here or in Agent Face, and
 * a saved theme naming a shape that has since left the registry falls back to that entry's
 * default.
 */

export const BOT_THEME_KEY = "graphban.botTheme.v1";

export type ThemeAxis = "model" | "issue";

export const ISSUE_TYPES: IssueType[] = ["bug", "feature", "enhancement", "feedback"];

/**
 * One theme entry per vendor behind `canonical_vendor()` — the values of `VENDOR_BY_HARNESS`,
 * in first-seen order — so Grok, Qwen, DeepSeek and gbagent can each be given their own shape.
 */
export const THEME_VENDORS: string[] = Array.from(new Set(Object.values(VENDOR_BY_HARNESS)));

/** The colours a theme may pick from: every face colour and every issue-type colour. */
export interface ThemeColor {
  id: string;
  label: string;
  /** A token reference, never a hex. */
  value: string;
}

export const THEME_COLORS: ThemeColor[] = [
  ...Object.entries(FACE_BY_VENDOR).map(([vendor, value]) => ({
    id: `face:${vendor}`,
    label: vendor === "undeclared" ? "Grey" : vendor,
    value,
  })),
  ...ISSUE_TYPES.map((t) => ({ id: `issue:${t}`, label: t[0]!.toUpperCase() + t.slice(1), value: ISSUE_COLOR[t] })),
];

const COLOR_BY_ID = new Map(THEME_COLORS.map((c) => [c.id, c]));

/** The default shape an issue type draws when the shape shows the issue type. */
export const DEFAULT_SHAPE_BY_ISSUE: Record<IssueType, FaceShape> = {
  bug: "triangle",
  feature: "square",
  enhancement: "pentagon",
  feedback: "circle",
};

export interface BotTheme {
  /** What the shape shows. */
  shapeBy: ThemeAxis;
  /** What the colour shows. */
  colorBy: ThemeAxis;
  /** Vendor (as `modelVendor()` names it) → shape name. */
  vendorShape: Record<string, string>;
  /** Vendor → `THEME_COLORS` id. */
  vendorColor: Record<string, string>;
  issueShape: Record<IssueType, string>;
  issueColor: Record<IssueType, string>;
}

export function defaultTheme(): BotTheme {
  return {
    shapeBy: "model",
    // The kit's own rule: the model colours a face that stands alone, the issue type one on a ticket.
    colorBy: "issue",
    vendorShape: Object.fromEntries(THEME_VENDORS.map((v) => [v, DEFAULT_SHAPE_BY_VENDOR[v] ?? OTHER_VENDOR_SHAPE])),
    vendorColor: Object.fromEntries(THEME_VENDORS.map((v) => [v, `face:${v}`])),
    issueShape: { ...DEFAULT_SHAPE_BY_ISSUE },
    issueColor: Object.fromEntries(ISSUE_TYPES.map((t) => [t, `issue:${t}`])) as Record<IssueType, string>,
  };
}

/** Every shape the registry holds right now, in registry order. */
export function themeShapes(): FaceShape[] {
  return Object.keys(SHAPES) as FaceShape[];
}

function isShape(s: unknown): s is FaceShape {
  return typeof s === "string" && Object.prototype.hasOwnProperty.call(SHAPES, s);
}

function isColor(c: unknown): c is string {
  return typeof c === "string" && COLOR_BY_ID.has(c);
}

function pick<K extends string>(
  saved: unknown,
  defaults: Record<K, string>,
  valid: (v: unknown) => boolean,
): Record<K, string> {
  const out = { ...defaults };
  if (saved && typeof saved === "object") {
    for (const k of Object.keys(defaults) as K[]) {
      const v = (saved as Record<string, unknown>)[k];
      if (valid(v)) out[k] = v as string;
    }
  }
  return out;
}

/**
 * Read a saved theme, keeping each entry that still names a registry shape or a theme colour
 * and falling back to that entry's default for any that does not.
 */
export function normalizeTheme(raw: unknown): BotTheme {
  const d = defaultTheme();
  if (!raw || typeof raw !== "object") return d;
  const r = raw as Partial<Record<keyof BotTheme, unknown>>;
  const axis = (v: unknown, fallback: ThemeAxis): ThemeAxis => (v === "model" || v === "issue" ? v : fallback);
  return {
    shapeBy: axis(r.shapeBy, d.shapeBy),
    colorBy: axis(r.colorBy, d.colorBy),
    vendorShape: pick(r.vendorShape, d.vendorShape, isShape),
    vendorColor: pick(r.vendorColor, d.vendorColor, isColor),
    issueShape: pick(r.issueShape, d.issueShape, isShape),
    issueColor: pick(r.issueColor, d.issueColor, isColor),
  };
}

function storage(): Storage | null {
  try {
    return typeof window !== "undefined" ? window.localStorage : null;
  } catch {
    return null;
  }
}

export function loadTheme(): BotTheme {
  const raw = storage()?.getItem(BOT_THEME_KEY);
  if (!raw) return defaultTheme();
  try {
    return normalizeTheme(JSON.parse(raw));
  } catch {
    return defaultTheme();
  }
}

const listeners = new Set<() => void>();

export function saveTheme(theme: BotTheme): void {
  try {
    storage()?.setItem(BOT_THEME_KEY, JSON.stringify(theme));
  } catch {
    // Storage full or blocked: the theme still applies until the page reloads.
  }
  listeners.forEach((l) => l());
}

/** Reset returns to the defaults: the saved theme is removed, not overwritten. */
export function resetTheme(): void {
  try {
    storage()?.removeItem(BOT_THEME_KEY);
  } catch {
    // ignore
  }
  listeners.forEach((l) => l());
}

export interface ThemedFace {
  shape: FaceShape | typeof UNDECLARED_SHAPE;
  color: string;
}

/**
 * The shape and colour a face draws under a theme. An axis set to the issue type applies only
 * to a face on a ticket; a face standing alone has no issue type and shows its model. An agent
 * that declared nothing keeps the undeclared mark — a theme gives vendors shapes, and a missing
 * field is not a vendor.
 */
export function themedFace(
  theme: BotTheme,
  vendor: string,
  model: string,
  issueType?: IssueType | null,
): ThemedFace {
  const company = modelVendor(vendor, model);
  const defaultShape = faceShape(vendor, model);
  let shape: ThemedFace["shape"] = defaultShape;
  if (theme.shapeBy === "issue" && issueType) {
    const s = theme.issueShape[issueType];
    shape = isShape(s) ? s : DEFAULT_SHAPE_BY_ISSUE[issueType];
  } else if (defaultShape !== UNDECLARED_SHAPE) {
    const s = theme.vendorShape[company];
    if (isShape(s)) shape = s;
  }

  let color: string;
  if (theme.colorBy === "issue" && issueType) {
    color = COLOR_BY_ID.get(theme.issueColor[issueType])?.value ?? ISSUE_COLOR[issueType];
  } else {
    const id = theme.vendorColor[company];
    color = (id && COLOR_BY_ID.get(id)?.value) || faceColor(vendor, model);
  }
  return { shape, color };
}

/** The current theme, kept in step with every `saveTheme` / `resetTheme` in this tab and others. */
export function useBotTheme(): [BotTheme, (t: BotTheme) => void, () => void] {
  const [theme, setTheme] = useState<BotTheme>(loadTheme);
  useEffect(() => {
    const on = () => setTheme(loadTheme());
    listeners.add(on);
    const onStorage = (e: StorageEvent) => {
      if (e.key === null || e.key === BOT_THEME_KEY) on();
    };
    window.addEventListener("storage", onStorage);
    return () => {
      listeners.delete(on);
      window.removeEventListener("storage", onStorage);
    };
  }, []);
  const save = useCallback((t: BotTheme) => saveTheme(t), []);
  const reset = useCallback(() => resetTheme(), []);
  return [theme, save, reset];
}

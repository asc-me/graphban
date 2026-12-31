import { cn } from "@/lib/cn";
import { faceColor, modelFamily, modelVendor } from "@/lib/modelFamily";

import "./kit.css";
import { clampFaceSize, eyeRects, faceShape, type FaceShape, shapePath, UNDECLARED_SHAPE, useReducedMotion } from "./shapes";

/**
 * Agent Face (PRD-144, Kit components). Props only — it fetches nothing.
 *   - Shape is the model family: Claude a square, GPT and Cursor a circle, Gemini a diamond,
 *     every other vendor a hex (`shapes.ts`, one registry).
 *   - Colour is the model when the face stands alone, and the issue type when it sits on a
 *     ticket (pass `issueType`).
 *   - `shape` and `color` let a caller holding a theme give a family or an issue type any
 *     registry shape and any colour; left out, the defaults above apply.
 *
 * "The model" is the model family, not the model name. PRD-144 keys a face by one entry per
 * vendor behind `canonical_vendor()` — "the design's GPT face color", "each model family …
 * can be given any shape and any color" — and `faceColor()` in `lib/modelFamily.ts` is that
 * entry's default. So Opus and Sonnet are one family and draw one face: the same shape in
 * the same colour. Which model it is stays in the label, as text.
 *   - `variant` draws the unstick agent (a dashed ring with a U) and the escalation agent (a
 *     square with an up arrow). Both look the same whatever vendor, issue type, `shape` or
 *     `color` is passed, so a saved theme never restyles them.
 *   - `eyes` draws eyes on an agent face; `working` sets the face moving while its agent works
 *     (PRD-164). Both are off unless asked for, and reduced motion stops all movement.
 *   - Sizes 10 to 40 px; others are clamped.
 */
export type IssueType = "bug" | "feature" | "enhancement" | "feedback";
export type AgentFaceVariant = "agent" | "unstick" | "escalation";

export const ISSUE_COLOR: Record<IssueType, string> = {
  bug: "var(--color-ty-bug)",
  feature: "var(--color-ty-feature)",
  enhancement: "var(--color-ty-enhancement)",
  feedback: "var(--color-ty-feedback)",
};

const VARIANT_WORD: Record<AgentFaceVariant, string> = {
  agent: "",
  unstick: "unstick agent",
  escalation: "escalation agent",
};

export interface AgentFaceProps {
  vendor: string;
  model: string;
  /** Set when the face sits on a ticket: the fill becomes the issue type's colour. */
  issueType?: IssueType | null;
  variant?: AgentFaceVariant;
  /** A registry shape to draw instead of the family's default, e.g. from a saved theme. */
  shape?: FaceShape | null;
  /** A colour to fill with instead of the default, as a token reference (`var(--color-…)`). */
  color?: string | null;
  /** Draw eyes (agent faces only). */
  eyes?: boolean;
  /** The agent is at work: its eyes close now and then, the unstick ring turns, escalation lifts. */
  working?: boolean;
  size?: number;
  /** Who it is, e.g. an agent id. Read before the model in the label. */
  name?: string;
  className?: string;
}

export function AgentFace({
  vendor,
  model,
  issueType,
  variant = "agent",
  shape: shapeOverride,
  color,
  eyes = false,
  working = false,
  size,
  name,
  className,
}: AgentFaceProps) {
  const px = clampFaceSize(size);
  const reduced = useReducedMotion();
  const moving = working && !reduced;
  const shape =
    variant === "unstick" ? "ring" : variant === "escalation" ? "square" : (shapeOverride ?? faceShape(vendor, model));
  const family = modelFamily(vendor, model);
  const company = modelVendor(vendor, model);
  const fill = color ?? (issueType ? ISSUE_COLOR[issueType] : faceColor(vendor, model));
  const label = [name, `${family} (${company})`, VARIANT_WORD[variant], issueType ? `on a ${issueType}` : ""]
    .filter(Boolean)
    .join(", ");
  return (
    <svg
      role="img"
      aria-label={label}
      data-testid="agent-face"
      data-shape={shape}
      data-variant={variant}
      data-size={px}
      data-family={company}
      data-fill={variant !== "agent" ? variant : issueType ? `issue:${issueType}` : "model"}
      width={px}
      height={px}
      viewBox="0 0 20 20"
      className={cn("inline-block shrink-0 overflow-visible", className)}
    >
      <title>{label}</title>
      {variant === "agent" && (
        <path data-testid="agent-face-shape" d={shapePath(shape)} fill={fill} fillRule="evenodd" />
      )}
      {variant === "agent" && eyes && (
        <g data-testid="agent-face-eyes" className={moving ? "kit-eyelid" : undefined}>
          {eyeRects(shape).map((e) => (
            <rect
              key={e.x}
              x={e.x}
              y={e.y}
              width={e.w}
              height={e.h}
              rx="1"
              // The undeclared mark's eyes sit in its hole, so they take the face's own colour.
              fill={shape === UNDECLARED_SHAPE ? fill : "var(--color-bg)"}
            />
          ))}
        </g>
      )}
      {variant === "unstick" && (
        // The agent sent to free a blocked ticket.
        <g data-testid="agent-face-unstick" fill="none" stroke="var(--color-st-unstick)">
          <circle
            cx="10"
            cy="10"
            r="8.6"
            strokeWidth="2.4"
            strokeDasharray="4.2 2.55"
            className={moving ? "kit-orbit" : undefined}
          />
          <path d="M7.4 6.5v4.4a2.6 2.6 0 0 0 5.2 0V6.5" strokeWidth="1.9" />
        </g>
      )}
      {variant === "escalation" && (
        // The ticket stepped up a tier to reach this agent.
        <g data-testid="agent-face-escalation" className={moving ? "kit-lift" : undefined}>
          <rect
            x="0"
            y="0"
            width="20"
            height="20"
            rx="6"
            fill="none"
            stroke="var(--color-st-escalated)"
            strokeOpacity="0.35"
            strokeWidth="2"
          />
          <rect x="1" y="1" width="18" height="18" rx="5" fill="var(--color-st-escalated)" />
          <path d="M10 5l5 8.5H5z" fill="var(--color-bg)" />
        </g>
      )}
    </svg>
  );
}

import { cn } from "@/lib/cn";
import { faceColor, modelFamily, modelVendor } from "@/lib/modelFamily";

import { clampFaceSize, faceShape, type FaceShape, shapePath } from "./shapes";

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
 *   - `variant` marks the unstick agent and the escalation agent with a badge of their own.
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
  size,
  name,
  className,
}: AgentFaceProps) {
  const px = clampFaceSize(size);
  const shape = shapeOverride ?? faceShape(vendor, model);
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
      data-fill={issueType ? `issue:${issueType}` : "model"}
      width={px}
      height={px}
      viewBox="0 0 20 20"
      className={cn("inline-block shrink-0 overflow-visible", className)}
    >
      <title>{label}</title>
      <path data-testid="agent-face-shape" d={shapePath(shape)} fill={fill} fillRule="evenodd" />
      {variant === "unstick" && (
        // A wrench-like bar across the face: the agent sent to free a blocked ticket.
        <g data-testid="agent-face-unstick">
          <circle cx="16" cy="16" r="4.5" fill="var(--color-bg)" />
          <circle cx="16" cy="16" r="3.5" fill="var(--color-st-unstick)" />
          <path d="M14.2 17.8l3.6-3.6" stroke="var(--color-bg)" strokeWidth="1.2" strokeLinecap="round" />
        </g>
      )}
      {variant === "escalation" && (
        // An up-chevron badge: the ticket stepped up a tier to reach this agent.
        <g data-testid="agent-face-escalation">
          <circle cx="16" cy="16" r="4.5" fill="var(--color-bg)" />
          <circle cx="16" cy="16" r="3.5" fill="var(--color-st-escalated)" />
          <path d="M14.4 17l1.6-1.8l1.6 1.8" stroke="var(--color-bg)" strokeWidth="1.2" fill="none" strokeLinecap="round" />
        </g>
      )}
    </svg>
  );
}

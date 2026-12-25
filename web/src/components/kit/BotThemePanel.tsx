import { type ReactNode, useId } from "react";

import {
  type BotTheme,
  ISSUE_TYPES,
  THEME_COLORS,
  THEME_VENDORS,
  type ThemeAxis,
  themedFace,
  themeShapes,
  useBotTheme,
} from "@/lib/botTheme";
import { cn } from "@/lib/cn";

import { AgentFace, type AgentFaceProps, type IssueType } from "./AgentFace";
import { SHAPES } from "./shapes";

/**
 * Agent Face under the user's saved Bot theme. Same props as Agent Face; the theme supplies
 * `shape` and `color` unless the caller passes its own.
 */
export function ThemedAgentFace(props: AgentFaceProps) {
  const [theme] = useBotTheme();
  const t = themedFace(theme, props.vendor, props.model, props.issueType);
  return (
    <AgentFace
      {...props}
      shape={props.shape ?? (t.shape === "undeclared" ? null : t.shape)}
      color={props.color ?? t.color}
    />
  );
}

/** A sample model per theme vendor, so the preview face draws that vendor. */
const SAMPLE: Record<string, { vendor: string; model: string }> = {
  Anthropic: { vendor: "claude", model: "opus" },
  OpenAI: { vendor: "codex", model: "gpt-5" },
  Google: { vendor: "agy", model: "gemini-3" },
  xAI: { vendor: "grok", model: "grok-4" },
  Alibaba: { vendor: "qwen-code", model: "qwen3-coder" },
  DeepSeek: { vendor: "dsh", model: "deepseek-v3" },
  Cursor: { vendor: "cursor-agent", model: "composer" },
  Graphban: { vendor: "gbagent", model: "" },
};

const AXIS_WORD: Record<ThemeAxis, string> = { model: "Model", issue: "Issue type" };

const selectCls =
  "rounded border border-control bg-surface-2 px-1.5 py-0.5 text-xs text-fg focus-visible:outline focus-visible:outline-2";

function AxisChoice({
  label,
  value,
  onChange,
  name,
}: {
  label: string;
  value: ThemeAxis;
  onChange: (v: ThemeAxis) => void;
  name: string;
}) {
  return (
    <fieldset className="flex items-center gap-3 text-xs">
      <legend className="sr-only">{label}</legend>
      <span className="w-24 text-muted" aria-hidden>
        {label}
      </span>
      {(["model", "issue"] as ThemeAxis[]).map((axis) => (
        <label key={axis} className="flex items-center gap-1">
          <input type="radio" name={name} value={axis} checked={value === axis} onChange={() => onChange(axis)} />
          {AXIS_WORD[axis]}
        </label>
      ))}
    </fieldset>
  );
}

function Row({
  title,
  preview,
  shape,
  color,
  onShape,
  onColor,
}: {
  title: string;
  preview: ReactNode;
  shape: string;
  color: string;
  onShape: (s: string) => void;
  onColor: (c: string) => void;
}) {
  const shapes = themeShapes();
  return (
    <li className="flex items-center gap-2 py-0.5 text-xs" data-testid={`bot-theme-row-${title}`}>
      <span className="w-5">{preview}</span>
      <span className="w-24 truncate">{title}</span>
      <select aria-label={`${title} shape`} className={selectCls} value={shape} onChange={(e) => onShape(e.target.value)}>
        {shapes.map((s) => (
          <option key={s} value={s}>
            {SHAPES[s].label}
          </option>
        ))}
      </select>
      <select aria-label={`${title} colour`} className={selectCls} value={color} onChange={(e) => onColor(e.target.value)}>
        {THEME_COLORS.map((c) => (
          <option key={c.id} value={c.id}>
            {c.label}
          </option>
        ))}
      </select>
    </li>
  );
}

/**
 * Bot theme (PRD-144). Choose what a face's shape and colour show, give each model family and
 * each issue type any shape and colour, and Reset to the defaults. Saved in this browser only.
 */
export function BotThemePanel({ className }: { className?: string }) {
  const [theme, save, reset] = useBotTheme();
  const id = useId();
  const set = (patch: Partial<BotTheme>) => save({ ...theme, ...patch });

  return (
    <section aria-label="Bot theme" className={cn("flex flex-col gap-3", className)} data-testid="bot-theme-panel">
      <p className="text-xs text-muted">Saved in this browser only. It does not follow you to another device.</p>
      <div className="flex flex-col gap-1">
        <AxisChoice label="Shape shows" name={`${id}-shape`} value={theme.shapeBy} onChange={(shapeBy) => set({ shapeBy })} />
        <AxisChoice label="Colour shows" name={`${id}-color`} value={theme.colorBy} onChange={(colorBy) => set({ colorBy })} />
      </div>

      <div>
        <h3 className="mb-1 text-xs font-medium">Model families</h3>
        <ul>
          {THEME_VENDORS.map((v) => {
            const s = SAMPLE[v] ?? { vendor: v, model: "" };
            const face = themedFace({ ...theme, shapeBy: "model", colorBy: "model" }, s.vendor, s.model);
            return (
              <Row
                key={v}
                title={v}
                preview={<AgentFace vendor={s.vendor} model={s.model} size={14} shape={face.shape === "undeclared" ? null : face.shape} color={face.color} />}
                shape={theme.vendorShape[v]!}
                color={theme.vendorColor[v]!}
                onShape={(shape) => set({ vendorShape: { ...theme.vendorShape, [v]: shape } })}
                onColor={(color) => set({ vendorColor: { ...theme.vendorColor, [v]: color } })}
              />
            );
          })}
        </ul>
      </div>

      <div>
        <h3 className="mb-1 text-xs font-medium">Issue types</h3>
        <ul>
          {ISSUE_TYPES.map((t: IssueType) => {
            const face = themedFace({ ...theme, shapeBy: "issue", colorBy: "issue" }, "claude", "opus", t);
            return (
              <Row
                key={t}
                title={t}
                preview={<AgentFace vendor="claude" model="opus" issueType={t} size={14} shape={face.shape === "undeclared" ? null : face.shape} color={face.color} />}
                shape={theme.issueShape[t]}
                color={theme.issueColor[t]}
                onShape={(shape) => set({ issueShape: { ...theme.issueShape, [t]: shape } })}
                onColor={(color) => set({ issueColor: { ...theme.issueColor, [t]: color } })}
              />
            );
          })}
        </ul>
      </div>

      <div>
        <button
          type="button"
          onClick={reset}
          className="rounded border border-control px-2 py-0.5 text-xs hover:bg-surface-3 focus-visible:outline focus-visible:outline-2"
        >
          Reset
        </button>
      </div>
    </section>
  );
}

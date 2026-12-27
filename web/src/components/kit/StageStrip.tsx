import { cn } from "@/lib/cn";

/**
 * Stage Strip (PRD-144, Kit components): Spec, Plan, Build, Review, Merge, Release, Learn,
 * with a count at each. Props only. Stage is derived for display and never stored. A stage
 * with no count given shows 0; the caller decides what is counted (agents working there now).
 */
export const STAGES = ["spec", "plan", "build", "review", "merge", "release", "learn"] as const;
export type Stage = (typeof STAGES)[number];

export const STAGE_LABEL: Record<Stage, string> = {
  spec: "Spec",
  plan: "Plan",
  build: "Build",
  review: "Review",
  merge: "Merge",
  release: "Release",
  learn: "Learn",
};

export interface StageStripProps {
  counts: Partial<Record<Stage, number>>;
  /** Highlights one stage, e.g. the stage a ticket sits at. */
  active?: Stage | null;
  className?: string;
}

export function StageStrip({ counts, active, className }: StageStripProps) {
  return (
    <ol data-testid="stage-strip" className={cn("flex items-stretch gap-px text-xs", className)}>
      {STAGES.map((s) => {
        const n = counts[s] ?? 0;
        const on = s === active;
        return (
          <li
            key={s}
            data-testid="stage-cell"
            data-stage={s}
            data-count={n}
            aria-current={on ? "step" : undefined}
            className={cn(
              "flex min-w-0 flex-1 items-baseline justify-between gap-1 border-b-2 px-1.5 py-1",
              on ? "border-accent text-fg" : "border-line text-muted",
              n === 0 && !on && "opacity-60",
            )}
          >
            <span>{STAGE_LABEL[s]}</span>
            <span data-testid="stage-count" className="font-mono tabular-nums">
              {n}
            </span>
          </li>
        );
      })}
    </ol>
  );
}

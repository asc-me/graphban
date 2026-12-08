import { useState } from "react";

import { cn } from "@/lib/cn";
import { useHarnessSavings } from "@/lib/queries";
import type { HarnessSavings, SavingsGroup, SavingsScorer } from "@/lib/types";

/** The windows a person can pick; the server accepts 1–1000 days. */
export const SAVINGS_WINDOWS = [7, 30, 90, 180, 365] as const;

const pct = (r: number | null) => (r === null ? "—" : `${Math.round(r * 100)}%`);
const num = (v: number | null) => (v === null ? "—" : v.toLocaleString("en-US"));

/** Seconds as a short duration; null is unreported, never zero. */
export function duration(s: number | null): string {
  if (s === null) return "—";
  const sign = s < 0 ? "−" : "";
  const a = Math.abs(s);
  if (a >= 3600) return `${sign}${(a / 3600).toFixed(1)}h`;
  if (a >= 60) return `${sign}${Math.round(a / 60)}m`;
  return `${sign}${Math.round(a)}s`;
}

/**
 * The scorer's calibration figures, flattened from its stored `s0`: the gate, then every
 * numeric figure (top level and under `metrics`). Shown BESIDE the measured ones so
 * calibration and production can be compared — never instead of them.
 */
export function calibrationFigures(s0: Record<string, unknown> | null): { key: string; value: string }[] {
  if (!s0) return [];
  const out: { key: string; value: string }[] = [];
  if (typeof s0.pass === "boolean") out.push({ key: "gate", value: s0.pass ? "passed" : "failed" });
  const add = (prefix: string, obj: Record<string, unknown>) => {
    for (const [k, v] of Object.entries(obj)) {
      if (typeof v === "number") out.push({ key: `${prefix}${k}`, value: String(v) });
    }
  };
  add("", s0);
  if (s0.metrics && typeof s0.metrics === "object") add("", s0.metrics as Record<string, unknown>);
  return out;
}

function GroupRow({ label, g, testid }: { label: string; g: SavingsGroup; testid: string }) {
  return (
    <tr data-testid={testid} data-below-floor={g.below_floor ? "true" : "false"}>
      <td className="py-1 pr-4 text-muted">{label}</td>
      <td className="py-1 pr-4" data-testid={`${testid}-n`}>n={g.n}</td>
      <td className="py-1 pr-4">{pct(g.sign_off_rate)} <span className="text-faint">({g.signed_off} signed off)</span></td>
      <td className="py-1 pr-4">{duration(g.wall_seconds_per_sign_off)}</td>
      <td className="py-1 pr-4">{num(g.tokens_per_sign_off)}</td>
    </tr>
  );
}

function ScorerRow({ s, floor }: { s: SavingsScorer; floor: number }) {
  const grey = s.below_floor;
  return (
    <div
      data-testid="savings-scorer"
      data-below-floor={grey ? "true" : "false"}
      className={cn("flex flex-col gap-2 py-2.5", grey && "text-faint opacity-70")}
    >
      <div className="flex flex-wrap items-baseline gap-x-2.5 font-mono text-small">
        <span className={grey ? "text-faint" : "text-fg"} data-testid="savings-head">
          {s.head ?? "scorer not recorded"}
        </span>
        {grey && (
          <span data-testid="savings-below-floor" className="text-[11px]">
            below the floor — routed n={s.routed.n}, holdout n={s.holdout.n} of {floor} per group. Not a saving.
          </span>
        )}
      </div>
      <table className="w-full font-mono text-small">
        <thead>
          <tr className="text-left text-[10.5px] text-faint">
            <th className="pr-4 font-normal">MEASURED</th>
            <th className="pr-4 font-normal">N</th>
            <th className="pr-4 font-normal">SIGN-OFF</th>
            <th className="pr-4 font-normal">WALL / SIGN-OFF</th>
            <th className="pr-4 font-normal">TOKENS / SIGN-OFF</th>
          </tr>
        </thead>
        <tbody>
          <GroupRow label="routed" g={s.routed} testid="savings-routed" />
          <GroupRow label="holdout" g={s.holdout} testid="savings-holdout" />
        </tbody>
      </table>
      <div className="flex flex-wrap gap-x-4 gap-y-1 font-mono text-small" data-testid="savings-estimates">
        <span>
          {grey ? "estimate (unproven)" : "saved per sign-off"}: {duration(s.saved_per_sign_off.wall_seconds)} wall ·{" "}
          {num(s.saved_per_sign_off.tokens)} tokens
        </span>
        <span>cheap failures avoided ≈ {num(s.cheap_failures_avoided)}</span>
        <span>cheap sign-offs forgone ≈ {num(s.cheap_sign_offs_forgone)}</span>
        <span className="text-faint">{s.frontier_routed} routed to frontier</span>
      </div>
    </div>
  );
}

function Calibration({ calibration }: { calibration: HarnessSavings["calibration"] }) {
  if (!calibration) {
    return (
      <div className="text-[12px] text-faint" data-testid="savings-calibration-none">
        No tier scorer is resolved for this project, so there are no calibration figures to compare.
      </div>
    );
  }
  const figures = calibrationFigures(calibration.s0);
  return (
    <div className="flex flex-col gap-1 font-mono text-small" data-testid="savings-calibration">
      <div className="text-[10.5px] text-faint">CALIBRATION — scorer in use</div>
      <div className="text-fg" data-testid="savings-calibration-head">{calibration.head}</div>
      {figures.length === 0 ? (
        <div className="text-faint">no calibration figures stored</div>
      ) : (
        figures.map((f) => (
          <div key={f.key} data-testid="savings-calibration-figure" className="text-muted">
            {f.key} <span className="text-fg">{f.value}</span>
          </div>
        ))
      )}
    </div>
  );
}

/**
 * GRPH-P117 "Savings report on the box": what tier routing saved over a window the person
 * picks — routed attempts against the holdout, one row per scorer head, each group's n
 * beside its figures — and the scorer's own calibration figures alongside. A row under the
 * floor in either group is grey, keeps its n, and is never presented as a saving.
 */
export function SavingsPanel({ projectId }: { projectId: string }) {
  const [windowDays, setWindowDays] = useState<number>(90);
  const { data, isLoading, isError } = useHarnessSavings(projectId, { windowDays });
  return (
    <section className="mt-3 rounded-[12px] border border-line-2 bg-surface px-4 py-3.5" data-testid="savings-panel">
      <div className="mb-2.5 flex flex-wrap items-baseline gap-x-2.5 gap-y-1">
        <h2 className="text-lead font-semibold">Tier routing savings</h2>
        <span className="text-[12px] text-faint">
          Routed first delegations against the holdout. Avoided and forgone are estimates from the holdout's rates.
        </span>
        <label className="ml-auto flex items-center gap-2 font-mono text-[10.5px] text-faint" htmlFor="savings-window">
          WINDOW
          <select
            id="savings-window"
            aria-label="Savings window"
            data-testid="savings-window"
            className="h-[26px] rounded-[8px] border border-control bg-surface-2 px-2 text-[12px] text-fg"
            value={windowDays}
            onChange={(e) => setWindowDays(Number(e.target.value))}
          >
            {SAVINGS_WINDOWS.map((d) => (
              <option key={d} value={d}>{d} days</option>
            ))}
          </select>
        </label>
      </div>
      {isError && !data ? (
        <div className="text-[12px] text-faint" data-testid="savings-error">
          The savings measure was not served. That is not a zero saving.
        </div>
      ) : isLoading || !data ? (
        <div className="text-[12px] text-faint" data-testid="savings-loading">Loading…</div>
      ) : (
        <div className="grid gap-4 md:grid-cols-[minmax(0,1fr)_260px]">
          <div className="flex flex-col divide-y divide-line-2/60">
            {data.scorers.length === 0 ? (
              <div className="py-2 text-[12px] text-faint" data-testid="savings-empty">
                No routed or held-out first delegations finished in the last {data.window_days} days.
              </div>
            ) : (
              data.scorers.map((s) => <ScorerRow key={s.head ?? ""} s={s} floor={data.floor} />)
            )}
          </div>
          <Calibration calibration={data.calibration} />
        </div>
      )}
    </section>
  );
}

import { type ReactNode, useState } from "react";

import { cn } from "@/lib/cn";
import { useHarnessSavings } from "@/lib/queries";
import type {
  CreatedToDoneWeek,
  HarnessSavings,
  RoutingCell,
  RoutingCellLeftOut,
  RoutingSaving,
  SavingsGroup,
  SavingsHeadlineCost,
  SavingsHeadlineTokens,
  SavingsScorer,
  SavingsWeek,
  TokensByModelAndTier,
} from "@/lib/types";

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
      <td className="py-1 pr-4">{tokens(g.tokens_per_sign_off)}</td>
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
          <span data-testid="savings-below-floor" className="text-small">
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
          {tokens(s.saved_per_sign_off.tokens)} tokens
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

/** Why a figure is unavailable, in words. An unknown code is shown as itself. */
const REASONS: Record<string, string> = {
  nothing_reported: "nothing reported in this period",
  no_holdout: "no holdout attempts to compare against",
  holdout_too_small: "fewer sign-offs than the floor in a group",
  not_reported: "tokens not reported",
  partially_reported: "tokens only partly reported",
  no_list_price: "a model has no list price",
  tokens_not_reported: "tokens not reported",
  tokens_partially_reported: "tokens only partly reported",
  tokens_no_holdout: "no holdout attempts to compare against",
  tokens_holdout_too_small: "fewer sign-offs than the floor in a group",
  none_done: "no item done this week",
  not_measured: "durations not measured",
  mixed: "several reasons across tiers",
};
export const reasonText = (r: string | null | undefined) => (r ? REASONS[r] ?? r.replace(/_/g, " ") : "no figure");

/** Whole tokens with a sign; null is unavailable, never zero. */
export const tokens = (v: number | null | undefined) => {
  if (v === null || v === undefined) return "—";
  const r = Math.round(v);
  return `${r < 0 ? "−" : ""}${Math.abs(r).toLocaleString("en-US")}`;
};

/** US dollars; null is unavailable, never $0. */
export function usd(v: number | null | undefined): string {
  if (v === null || v === undefined) return "—";
  const sign = v < 0 ? "−" : "";
  return `${sign}$${Math.abs(v).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

function Headline({
  testid,
  label,
  value,
  partial,
  reason,
  note,
}: {
  testid: string;
  label: string;
  value: string | null;
  partial?: boolean;
  reason?: string;
  note?: ReactNode;
}) {
  return (
    <div className="flex flex-col gap-1 rounded-[10px] border border-line-2 bg-surface-2 px-3 py-2.5" data-testid={testid}>
      <div className="font-mono text-[10.5px] text-faint">{label}</div>
      {value === null ? (
        <div className="text-[12px] text-faint" data-testid={`${testid}-unavailable`}>
          unavailable — {reasonText(reason)}
        </div>
      ) : (
        <div className="font-mono text-lead text-fg" data-testid={`${testid}-value`}>{value}</div>
      )}
      {partial && value !== null && (
        <div className="text-small text-faint" data-testid={`${testid}-partial`}>
          partial — some tiers have no figure or were left out
        </div>
      )}
      {note}
    </div>
  );
}

function TokensSaved({ h }: { h: SavingsHeadlineTokens }) {
  return (
    <Headline testid="savings-tokens-saved" label="TOKENS SAVED" value={h.tokens === null ? null : tokens(h.tokens)}
      partial={h.partial} reason={h.reason} />
  );
}

function CostSaved({ h }: { h: SavingsHeadlineCost }) {
  return (
    <Headline
      testid="savings-cost-saved"
      label="COST SAVED AT LIST PRICES"
      value={h.usd === null ? null : usd(h.usd)}
      partial={h.partial}
      reason={h.reason}
      note={
        <div className="font-mono text-small text-faint" data-testid="savings-price-version">
          list prices · price table {h.price_version}
        </div>
      }
    />
  );
}

/**
 * The weekly trend. A week with a figure is a bar scaled to the largest week; a week with
 * no figure is a hollow slot whose title says why — never a zero-height bar, because no
 * figure is not a zero saving. The current week is marked "so far".
 */
/** "2026-12-06" as "Dec 6", read as a calendar date so no timezone shifts it. */
function shortDate(iso: string): string {
  const [, m, d] = iso.split("-").map(Number);
  const months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  return `${months[m - 1]} ${d}`;
}

function WeeklyTrend({ weeks }: { weeks: SavingsWeek[] }) {
  const max = Math.max(1, ...weeks.map((w) => (w.tokens === null ? 0 : Math.abs(w.tokens))));
  return (
    <div className="flex flex-col gap-1 rounded-[10px] border border-line-2 bg-surface-2 px-3 py-2.5" data-testid="savings-weekly">
      <div className="font-mono text-[10.5px] text-faint">TOKENS SAVED BY WEEK</div>
      {weeks.length === 0 ? (
        <div className="text-[12px] text-faint">no weeks in the window</div>
      ) : (
        <div className="flex h-[56px] items-end gap-[3px]" role="list">
          {weeks.map((w) => {
            const soFar = (w.this_week_so_far ? " (this week so far)" : "")
              + (w.partial_from ? ` (from ${shortDate(w.partial_from)})` : "");
            if (w.tokens === null) {
              const title = `${w.week}${soFar}: no figure — ${reasonText(w.reason)}`;
              return (
                <div
                  key={w.week}
                  role="listitem"
                  title={title}
                  aria-label={title}
                  data-testid="savings-week-missing"
                  data-week={w.week}
                  className="h-full min-w-[6px] flex-1 rounded-[3px] border border-dashed border-line-2"
                />
              );
            }
            const title = `${w.week}${soFar}: ${tokens(w.tokens)} tokens${w.partial ? " (partial)" : ""}`;
            const height = Math.max(4, Math.round((Math.abs(w.tokens) / max) * 100));
            return (
              <div
                key={w.week}
                role="listitem"
                title={title}
                aria-label={title}
                data-testid="savings-week-bar"
                data-week={w.week}
                data-tokens={w.tokens}
                style={{ height: `${height}%` }}
                className={cn(
                  "min-w-[6px] flex-1 rounded-[3px]",
                  w.tokens < 0 ? "bg-danger/70" : "bg-accent",
                  w.this_week_so_far && "opacity-50",
                )}
              />
            );
          })}
        </div>
      )}
      <div className="text-small text-faint">
        Each week compares its own routed and holdout attempts; the weeks do not add up to the total.
      </div>
    </div>
  );
}

function TierCells({ cells }: { cells: RoutingCell[] }) {
  if (cells.length === 0) return null;
  return (
    <div className="flex flex-col gap-1" data-testid="savings-tier-cells">
      <div className="font-mono text-[10.5px] text-faint">PER TIER</div>
      <table className="w-full font-mono text-small">
        <thead>
          <tr className="text-left text-[10.5px] text-faint">
            <th className="pr-4 font-normal">TIER</th>
            <th className="pr-4 font-normal">SIGN-OFFS (ROUTED / HOLDOUT)</th>
            <th className="pr-4 font-normal">TOKENS SAVED</th>
            <th className="pr-4 font-normal">WALL SAVED</th>
            <th className="pr-4 font-normal">COST SAVED</th>
          </tr>
        </thead>
        <tbody>
          {cells.map((c) => (
            <tr key={c.tier_requested} data-testid="savings-tier-cell" data-tier={c.tier_requested}>
              <td className="py-1 pr-4 text-fg">{c.tier_requested || "unset"}</td>
              <td className="py-1 pr-4">{c.routed_signed_off} / {c.holdout_signed_off}</td>
              <td className="py-1 pr-4" title={c.saving_tokens === null ? reasonText(c.tokens_reason) : undefined}>
                {tokens(c.saving_tokens)}
              </td>
              <td className="py-1 pr-4" title={c.saving_seconds === null ? reasonText(c.seconds_reason) : undefined}>
                {duration(c.saving_seconds)}
              </td>
              <td className="py-1 pr-4" data-testid="savings-tier-cell-usd">
                {c.saving_usd === null ? (
                  <span className="text-faint">
                    — {reasonText(c.usd_reason)}
                    {c.unpriced_models?.length ? ` (${c.unpriced_models.join(", ")})` : ""}
                  </span>
                ) : (
                  usd(c.saving_usd)
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function LeftOut({ cells, floor }: { cells: RoutingCellLeftOut[]; floor: number }) {
  if (cells.length === 0) return null;
  return (
    <div className="flex flex-col gap-1" data-testid="savings-left-out">
      <div className="font-mono text-[10.5px] text-faint">LEFT OUT — under the floor of {floor} sign-offs per group, not summed in</div>
      {cells.map((c) => (
        <div key={c.tier_requested} className="font-mono text-small text-muted" data-testid="savings-left-out-cell"
          data-tier={c.tier_requested} data-reason={c.reason}>
          <span className="text-fg">{c.tier_requested || "unset"}</span> — {reasonText(c.reason)} · routed{" "}
          {c.routed_signed_off}, holdout {c.holdout_signed_off} signed off
        </div>
      ))}
    </div>
  );
}

function ModelTierTokens({ t }: { t: TokensByModelAndTier }) {
  return (
    <div className="flex flex-col gap-1" data-testid="savings-model-tier">
      <div className="font-mono text-[10.5px] text-faint">
        TOKENS BY MODEL AND TIER · list prices, price table {t.price_version}
      </div>
      {t.rows.length === 0 ? (
        <div className="text-[12px] text-faint">no finished attempts in the window</div>
      ) : (
        <table className="w-full font-mono text-small">
          <thead>
            <tr className="text-left text-[10.5px] text-faint">
              <th className="pr-4 font-normal">TIER</th>
              <th className="pr-4 font-normal">MODEL</th>
              <th className="pr-4 font-normal">ATTEMPTS</th>
              <th className="pr-4 font-normal">TOKENS</th>
              <th className="pr-4 font-normal">COST</th>
            </tr>
          </thead>
          <tbody>
            {t.rows.map((r) => (
              <tr key={`${r.tier_requested}|${r.vendor}|${r.model}`} data-testid="savings-model-tier-row">
                <td className="py-1 pr-4">{r.tier_requested || "unset"}</td>
                <td className="py-1 pr-4 text-fg">{r.vendor ? `${r.vendor} ` : ""}{r.model || "unknown"}</td>
                <td className="py-1 pr-4">{r.attempts_finished}</td>
                <td className="py-1 pr-4">
                  {r.tokens === null ? (
                    <span className="text-faint">— {reasonText(r.tokens_reason)}</span>
                  ) : (
                    <>
                      {tokens(r.tokens)}
                      {r.tokens_partial && <span className="text-faint"> ({r.tokens_attempts} of {r.attempts_finished} reported)</span>}
                    </>
                  )}
                </td>
                <td className="py-1 pr-4">
                  {r.usd === null ? <span className="text-faint">— {reasonText(r.usd_reason)}</span> : usd(r.usd)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}

function CreatedToDone({ weeks }: { weeks: CreatedToDoneWeek[] }) {
  return (
    <div className="flex flex-col gap-1" data-testid="savings-created-to-done">
      <div className="font-mono text-[10.5px] text-faint">CREATED TO DONE BY WEEK</div>
      {weeks.length === 0 ? (
        <div className="text-[12px] text-faint">no item created or done in the window</div>
      ) : (
        <table className="w-full font-mono text-small">
          <thead>
            <tr className="text-left text-[10.5px] text-faint">
              <th className="pr-4 font-normal">WEEK</th>
              <th className="pr-4 font-normal">CREATED</th>
              <th className="pr-4 font-normal">DONE</th>
              <th className="pr-4 font-normal">MEAN CREATED → DONE</th>
            </tr>
          </thead>
          <tbody>
            {weeks.map((w) => (
              <tr key={w.week} data-testid="savings-created-to-done-row">
                <td className="py-1 pr-4">{w.week}{w.partial_from && <span className="text-faint" data-testid="savings-week-partial"> (from {shortDate(w.partial_from)})</span>}{w.this_week_so_far && <span className="text-faint"> (so far)</span>}</td>
                <td className="py-1 pr-4">{w.items_created}</td>
                <td className="py-1 pr-4">{w.items_done}</td>
                <td className="py-1 pr-4">
                  {w.mean_seconds === null ? (
                    <span className="text-faint">— {reasonText(w.reason)}</span>
                  ) : (
                    <>
                      {duration(w.mean_seconds)} <span className="text-faint">over {w.created_to_done_count}</span>
                    </>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}

/** The left-out cells of either shape: listed apart when available, every cell when not. */
function leftOutOf(r: RoutingSaving): RoutingCellLeftOut[] {
  return r.status === "available" ? r.cells_left_out.cells : r.cells;
}

/**
 * GRPH-P126 Behaviour "Savings panels": three headline panels — tokens saved, cost saved at
 * list prices with the price version, and the weekly trend — then the per-tier cells, the
 * left-out cells with their reasons, tokens by model and tier, and created to done by week.
 * Rendered only when the server serves the savings report (GRPH-2467).
 */
export function SavingsReport({ data }: { data: HarnessSavings }) {
  const { tokens_saved, cost_saved, weekly_tokens_saved, routing_saving } = data;
  if (!tokens_saved || !cost_saved || !weekly_tokens_saved) return null;
  return (
    <div className="mb-4 flex flex-col gap-4" data-testid="savings-report">
      <div className="grid gap-3 md:grid-cols-3">
        <TokensSaved h={tokens_saved} />
        <CostSaved h={cost_saved} />
        <WeeklyTrend weeks={weekly_tokens_saved} />
      </div>
      {routing_saving && (
        <>
          {routing_saving.status === "available" && <TierCells cells={routing_saving.cells} />}
          <LeftOut cells={leftOutOf(routing_saving)} floor={routing_saving.floor} />
        </>
      )}
      {data.tokens_by_model_and_tier && <ModelTierTokens t={data.tokens_by_model_and_tier} />}
      {data.created_to_done_by_week && <CreatedToDone weeks={data.created_to_done_by_week} />}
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
        <>
        <SavingsReport data={data} />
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
        </>
      )}
    </section>
  );
}

import { useState } from "react";
import { Link } from "react-router-dom";

import { Button } from "@/components/ui/button";
import { useProjectCtx } from "@/features/ProjectContext";
import { errorDetail } from "@/lib/errors";
import { useFleetTierMap, useMachines, useRemoveMachine } from "@/lib/queries";
import { relTime } from "@/lib/relTime";
import { projectPath } from "@/lib/routes";
import type { FleetTierCell, Machine, MachineHarness } from "@/lib/types";

/**
 * A report older than this is history, not current status (GRPH-1442, GRPH-2150): the machine
 * reads "last seen <date>" and a clean report reads STALE, never ✓ CLEAN.
 */
export const STALE_DAYS = 7;

/** True when `iso` parses and is older than STALE_DAYS. An unparseable time is not stale here. */
export function isStaleAt(iso: string | null | undefined, now = Date.now()): boolean {
  const t = Date.parse(iso ?? "");
  return Number.isFinite(t) && now - t > STALE_DAYS * 86400_000;
}

export function lastSeenDate(iso: string): string {
  return new Date(iso).toLocaleDateString();
}

/**
 * ONE state per machine, worded and coloured the same here and on the dashboard card:
 * ✓ CLEAN (green), × REPORTED · n FAIL (failure red), ○ NEVER REPORTED (grey) — plus
 * ? REPORTED · UNKNOWN (muted) for a report with no FAIL that was still not all-PASS.
 */
export function MachineState({ machine, staleSince }: {
  machine: Pick<Machine, "state" | "fail_count"> & { unknowns?: number } | null;
  /** The report time when it is older than STALE_DAYS: a clean report that old reads STALE. */
  staleSince?: string | null;
}) {
  if (!machine) {
    return <span data-state="never" className="font-mono text-small text-faint">○ NEVER REPORTED</span>;
  }
  if (machine.state === "failed") {
    return (
      <span data-state="failed" className="font-mono text-small text-danger">
        × REPORTED · {machine.fail_count} FAIL
      </span>
    );
  }
  if (machine.state === "unknown") {
    // No FAIL, but not all PASS either: a check that could not run is never a pass.
    return (
      <span data-state="unknown" className="font-mono text-small text-muted">
        ? REPORTED · {machine.unknowns ? `${machine.unknowns} ` : ""}UNKNOWN
      </span>
    );
  }
  if (staleSince) {
    // Clean once, too long ago to say anything about now.
    return (
      <span data-state="stale" className="font-mono text-small text-muted">
        STALE · last seen {lastSeenDate(staleSince)}
      </span>
    );
  }
  return <span data-state="clean" className="font-mono text-small text-accent">✓ CLEAN</span>;
}

export function isStale(m: Machine, now = Date.now()): boolean {
  return isStaleAt(m.last_reported_at, now);
}

/** What a person runs on a machine this box cannot ask to scan (GRPH-2765). */
export const RESCAN_COMMAND = "gban harness list --rescan";

const TEST_STATE_LABEL: Record<string, string> = {
  available: "available",
  not_signed_in: "signed out",
  not_tested: "not tested",
  error: "error",
  not_installed: "not installed",
};

export type TierRead = "no-project" | "loading" | "error" | "unserved" | "ready";

/** A tier-map cell reduced to the three facts this page joins. */
export interface TierFact {
  harness: string;
  tier: string;
  model: string;
}

export type TierProblem = "not_installed" | "signed_out" | "not_tested_recently";

export interface TierWarning {
  tier: string;
  harness: string;
  problem: TierProblem;
}

/** Installed is the roster flag, not the AI-provider `state` (`not_offered` is still installed). */
export function isInstalledHarness(h: MachineHarness): boolean {
  return h.installed !== false && h.test_state !== "not_installed";
}

export function harnessTitle(h: MachineHarness): string {
  return h.display_name || h.label || h.name;
}

export function harnessStateLabel(h: MachineHarness): string {
  const base = TEST_STATE_LABEL[h.test_state ?? ""] ?? (isInstalledHarness(h) ? "not tested" : "not installed");
  if (isInstalledHarness(h) && h.freshness === "not_tested_recently") return `${base} · not tested recently`;
  return base;
}

/** `frontier · claude:opus`. A cell with no model does not grow a blank `:`. */
export function tierLabel(cell: TierFact): string {
  return cell.model ? `${cell.tier} · ${cell.harness}:${cell.model}` : `${cell.tier} · ${cell.harness}`;
}

export function tiersFor(name: string, cells: TierFact[]): string[] {
  const seen = new Set<string>();
  const labels: string[] = [];
  for (const cell of cells) {
    if (cell.harness !== name) continue;
    const label = tierLabel(cell);
    if (seen.has(label)) continue;
    seen.add(label);
    labels.push(label);
  }
  return labels;
}

/**
 * One warning per tier that names a harness this machine cannot start.
 *
 * Not installed and signed out are the acceptance cases. A test older than a day stays
 * the state it reported, and the warning does not trust it (GRPH-2761): a stale
 * `available` is not a clean tier.
 */
export function tierWarnings(rows: MachineHarness[] | undefined, cells: TierFact[]): TierWarning[] {
  const byName = new Map((rows ?? []).map((h) => [h.name, h]));
  const seen = new Set<string>();
  const out: TierWarning[] = [];
  for (const cell of cells) {
    if (!cell.harness || !cell.tier) continue;
    const key = `${cell.tier}\0${cell.harness}`;
    if (seen.has(key)) continue;
    seen.add(key);
    const row = byName.get(cell.harness);
    if (!row || !isInstalledHarness(row)) {
      out.push({ tier: cell.tier, harness: cell.harness, problem: "not_installed" });
    } else if (row.test_state === "not_signed_in") {
      out.push({ tier: cell.tier, harness: cell.harness, problem: "signed_out" });
    } else if (row.freshness === "not_tested_recently") {
      out.push({ tier: cell.tier, harness: cell.harness, problem: "not_tested_recently" });
    }
  }
  return out;
}

export function warningText(w: TierWarning): string {
  if (w.problem === "not_installed") {
    return `${w.tier} names ${w.harness}, which this machine does not have installed`;
  }
  if (w.problem === "signed_out") {
    return `${w.tier} names ${w.harness}, which is signed out`;
  }
  return `${w.tier} names ${w.harness}, whose last test is too old to trust`;
}

function tierFacts(cells: FleetTierCell[] | undefined): TierFact[] {
  return (cells ?? []).map((c) => ({
    harness: c.harness, tier: c.tier, model: c.effective_model,
  }));
}

function TierMapNote({ read }: { read: TierRead }) {
  if (read === "ready") return null;
  if (read === "no-project") {
    return (
      <p className="text-[13px] text-muted" data-testid="tier-map-status">
        Open a project to see which tier each harness serves.
      </p>
    );
  }
  if (read === "loading") {
    return <p className="text-[13px] text-muted" data-testid="tier-map-status">Loading this project’s tier map…</p>;
  }
  if (read === "error") {
    return (
      <p role="alert" className="text-[13px] text-danger" data-testid="tier-map-status">
        Could not read this project’s tier map. A tier pointing at a missing harness would not show here.
      </p>
    );
  }
  return (
    <p className="text-[13px] text-muted" data-testid="tier-map-status">
      This project’s tier map has not been served, so a tier pointing at a missing harness would not show here.
    </p>
  );
}

function HarnessMark({ title, name }: { title: string; name: string }) {
  const letter = Array.from(title)[0]?.toUpperCase() || "?";
  return (
    <span
      aria-hidden
      data-testid={`harness-icon-${name}`}
      className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-md bg-surface-3 font-mono text-[12px] text-fg"
    >
      {letter}
    </span>
  );
}

function HarnessRow({ h, cells, read }: { h: MachineHarness; cells: TierFact[]; read: TierRead }) {
  const installed = isInstalledHarness(h);
  const title = harnessTitle(h);
  const stale = installed && h.freshness === "not_tested_recently";
  const tiers = read === "ready" ? tiersFor(h.name, cells) : [];
  return (
    <li
      data-testid={`harness-${h.name}`}
      data-installed={installed ? "true" : "false"}
      data-freshness={h.freshness ?? ""}
      className={`flex flex-wrap items-center gap-2 py-1.5 ${stale ? "text-muted" : ""}`}
    >
      <HarnessMark title={title} name={h.name} />
      <span className="font-medium text-fg">{title}</span>
      {h.vendor ? <span className="text-fg-2">{h.vendor}</span> : null}
      <span className="font-mono text-[12px] text-fg-2">{h.version || "—"}</span>
      <span className="font-mono text-[11px] uppercase tracking-wide text-muted">{harnessStateLabel(h)}</span>
      {read === "ready" ? (
        <span data-testid={`served-tier-${h.name}`} className="font-mono text-[12px] text-fg-2">
          {tiers.length > 0 ? tiers.join(", ") : "serves no tier on this project"}
        </span>
      ) : null}
      {installed ? (
        // The click that runs a test is GRPH-2763. This row only names the control.
        <Button type="button" variant="outline" size="sm" aria-label={`Test ${h.name}`}>
          Test
        </Button>
      ) : h.install ? (
        <code className="font-mono text-[12px] text-fg-2">{h.install}</code>
      ) : (
        <span className="text-[12px] text-muted">No install command in this report.</span>
      )}
      {installed && h.test_state === "not_signed_in" && h.sign_in ? (
        <span className="basis-full pl-9 text-[12px] text-muted">
          Sign in with <code className="font-mono text-fg-2">{h.sign_in}</code>
        </span>
      ) : null}
    </li>
  );
}

function MachineHarnesses({
  machine, cells, read, onRescan, rescanning, unreachable,
}: {
  machine: Machine;
  cells: TierFact[];
  read: TierRead;
  onRescan: () => void;
  rescanning: boolean;
  unreachable: boolean;
}) {
  const rows = machine.harness_states;
  const name = machine.label || machine.machine_id;
  if (!rows) {
    return (
      <div className="mt-3 border-t border-line pt-3" data-testid="machine-harnesses">
        <p className="text-[13px] text-muted" data-testid="harnesses-unknown">
          This report did not include a harness list.
        </p>
        <Rescan name={name} onRescan={onRescan} rescanning={rescanning} unreachable={unreachable} />
      </div>
    );
  }
  const installed = rows.filter(isInstalledHarness);
  const missing = rows.filter((h) => !isInstalledHarness(h));
  const warnings = read === "ready" ? tierWarnings(rows, cells) : [];
  return (
    <div className="mt-3 border-t border-line pt-3" data-testid="machine-harnesses">
      {warnings.length > 0 ? (
        <ul className="mb-2 space-y-1" data-testid="tier-warnings">
          {warnings.map((w) => (
            <li key={`${w.tier}-${w.harness}`} role="status" data-testid="tier-warning" className="text-[13px] text-danger">
              {warningText(w)}
            </li>
          ))}
        </ul>
      ) : null}
      <h3 className="font-mono text-[10px] uppercase tracking-wide text-faint">
        Installed harnesses ({installed.length})
      </h3>
      {installed.length === 0 ? (
        <p className="py-1 text-[13px] text-muted">None installed.</p>
      ) : (
        <ul data-testid="harnesses-installed">
          {installed.map((h) => <HarnessRow key={h.name} h={h} cells={cells} read={read} />)}
        </ul>
      )}
      <details className="mt-2" data-testid="harnesses-not-installed">
        <summary className="cursor-pointer font-mono text-[10px] uppercase tracking-wide text-faint">
          Not installed ({missing.length})
        </summary>
        {missing.length === 0 ? (
          <p className="py-1 text-[13px] text-muted">Every reported harness is installed.</p>
        ) : (
          <ul>
            {missing.map((h) => <HarnessRow key={h.name} h={h} cells={cells} read={read} />)}
          </ul>
        )}
      </details>
      <Rescan name={name} onRescan={onRescan} rescanning={rescanning} unreachable={unreachable} />
    </div>
  );
}

function Rescan({
  name, onRescan, rescanning, unreachable,
}: { name: string; onRescan: () => void; rescanning: boolean; unreachable: boolean }) {
  return (
    <div className="mt-2">
      <Button type="button" variant="ghost" size="sm" aria-label={`Rescan ${name}`} disabled={rescanning} onClick={onRescan}>
        Rescan
      </Button>
      {unreachable ? (
        <p className="mt-1 text-[13px] text-muted" data-testid="rescan-unreachable">
          This machine can’t be reached. Run <code className="font-mono text-fg-2">{RESCAN_COMMAND}</code> there.
        </p>
      ) : null}
    </div>
  );
}

export function MachinesPanel() {
  const { active, activeId } = useProjectCtx();
  const q = useMachines();
  const remove = useRemoveMachine();
  const tierMap = useFleetTierMap(activeId || undefined);
  const [unreachable, setUnreachable] = useState<Record<string, boolean>>({});
  const [rescanning, setRescanning] = useState<string | null>(null);
  const rows = q.data ?? [];
  const read: TierRead = !activeId
    ? "no-project"
    : tierMap.isError
      ? "error"
      : tierMap.isPending
        ? "loading"
        : (tierMap.data?.cells.length ?? 0) === 0
          ? "unserved"
          : "ready";
  const cells = read === "ready" ? tierFacts(tierMap.data?.cells) : [];
  const tierHref = active?.tag ? projectPath(active.tag, "fleet") : "/fleet";

  async function rescan(id: string) {
    setRescanning(id);
    const result = await q.refetch();
    setRescanning(null);
    // A failed read of the box is the load error above. Reaching the machine is a
    // different fact: this box stores reports, and it has no channel that asks one
    // to scan. Saying "reached" here would be the clean reading of a refetch.
    if (!result.isError) setUnreachable((prev) => ({ ...prev, [id]: true }));
  }

  return (
    <div className="space-y-4 p-5" data-testid="machines-panel">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <div>
          <h2 className="text-lead font-semibold">Machines</h2>
          <p className="mt-0.5 text-[13px] text-muted">
            Computers that ran <code>gban setup</code> or <code>gban doctor</code> and reported. A clean report
            is what turns “Connect your agent” ✓.
          </p>
        </div>
        <Link to={tierHref} className="text-[13px] text-muted underline">Tier map</Link>
      </div>
      {q.isError ? (
        <p role="alert" className="text-[13px] text-danger">Could not load machines: {errorDetail(q.error, "request failed")}</p>
      ) : q.isPending ? (
        <p className="text-[13px] text-muted">Loading…</p>
      ) : rows.length === 0 ? (
        <p className="text-[13px] text-muted" data-testid="machines-empty">
          <span className="font-mono text-small text-faint">○ NEVER REPORTED</span> — run{" "}
          <code>gban doctor</code> on a dev machine and it appears here.
        </p>
      ) : (
        <div className="space-y-3">
          <TierMapNote read={read} />
          {rows.map((m) => {
            const stale = isStale(m);
            const name = m.label || m.machine_id;
            return (
              <article key={m.id} className="rounded-md border border-line px-4 py-3" data-testid="machine-row">
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div>
                    <h3 className="text-[14px] font-semibold">{name}</h3>
                    <p className="mt-0.5 text-[13px] text-fg-2">
                      <span>{m.os || "—"}</span>
                      <span className="px-1.5 text-faint">·</span>
                      <span className="font-mono text-[12px]">gban {m.gban_version || "—"}</span>
                      <span className="px-1.5 text-faint">·</span>
                      <span className="font-mono text-[12px]">gbfleet {m.gbfleet_version || "—"}</span>
                      <span className="px-1.5 text-faint">·</span>
                      <span>
                        {stale ? `last seen ${lastSeenDate(m.last_reported_at)}` : relTime(m.last_reported_at) ?? "—"}
                      </span>
                    </p>
                  </div>
                  <div className="flex items-center gap-2">
                    <MachineState machine={m} staleSince={stale ? m.last_reported_at : null} />
                    <Button
                      variant="ghost"
                      size="sm"
                      disabled={remove.isPending}
                      aria-label={`Remove ${name}`}
                      onClick={() => remove.mutate(m.id)}
                    >
                      Remove
                    </Button>
                  </div>
                </div>
                <MachineHarnesses
                  machine={m}
                  cells={cells}
                  read={read}
                  rescanning={rescanning === m.id}
                  unreachable={!!unreachable[m.id]}
                  onRescan={() => { void rescan(m.id); }}
                />
              </article>
            );
          })}
        </div>
      )}
      {remove.isError ? (
        <p role="alert" className="text-[13px] text-danger">Could not remove: {errorDetail(remove.error, "request failed")}</p>
      ) : null}
    </div>
  );
}

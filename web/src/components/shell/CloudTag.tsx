import * as React from "react";

import { cn } from "@/lib/cn";
import { useSyncLocal, useSyncStatus } from "@/lib/queries";
import type { LocalSyncProject, SyncStatus } from "@/lib/types";

export type CloudTagState = "synced" | "pending" | "unknown" | "refused" | "syncing";

export interface CloudTagModel {
  state: CloudTagState;
  label: string;
  tooltip: string;
  /** `syncing` only: the share of records confirmed, 0..1. */
  progress?: number;
  /** `syncing` only: records are parked (amber), not just still sending (lime). */
  parked?: boolean;
}

/** A first sync's reading, or null when there is none to show (GRPH-2659). */
export interface BackfillProgress {
  state: "running" | "parked" | "done" | "refused";
  total: number;
  confirmed: number;
  parked: number;
  /** Confirmed over total; 1 for a project with nothing to send. */
  fraction: number;
  reasons: string[];
}

/**
 * The backfill a project reports, from `GET /api/sync/projects`. Null when there is no reading:
 * the read failed (`undefined`), the project is not at `sync` (`off`), or the save has not
 * counted yet (`seeding`, no totals). Unknown is null — never a 0% reading.
 */
export function backfillProgress(row: LocalSyncProject | undefined | null): BackfillProgress | null {
  if (!row || row.sync_level !== "sync") return null;
  const b = row.backfill as LocalSyncProject["backfill"] | { state: "running"; seeding: true } | null | undefined;
  if (!b || b.state === "off" || !("total" in b) || typeof b.total !== "number") return null;
  const total = Math.max(0, b.total);
  const confirmed = Math.min(Math.max(0, b.confirmed ?? 0), total);
  const parked = Math.max(0, b.parked ?? 0);
  const state = b.state === "running" && parked > 0 ? "parked" : b.state;
  return {
    state,
    total,
    confirmed,
    parked,
    fraction: total ? confirmed / total : 1,
    reasons: [...new Set(row.parked?.reasons ?? [])],
  };
}

/** `340 of 2,100 sent`. */
export function sentText(p: Pick<BackfillProgress, "confirmed" | "total">): string {
  return `${p.confirmed.toLocaleString("en-US")} of ${p.total.toLocaleString("en-US")} sent`;
}

/** `12 records waiting · retry_after` — the parked count and the first reason, when there is one. */
export function waitingText(p: Pick<BackfillProgress, "parked" | "reasons">): string {
  const n = p.parked.toLocaleString("en-US");
  const why = p.reasons[0];
  return `${n} ${p.parked === 1 ? "record" : "records"} waiting${why ? ` · ${why}` : ""}`;
}

function consoleName(url: string): string {
  if (!url) return "the console";
  try {
    return new URL(url).host;
  } catch {
    return url;
  }
}

function clock(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false });
}

/** Shown when a mapped project's cloud tag is not known yet (GRPH-1562). Never the id. */
export const UNKNOWN_CLOUD_TAG = "?";
export const UNKNOWN_TAG_TOOLTIP = "Couldn't read the cloud project's tag";

/** The cloud project's tag for display, uppercased, or `?` when unknown — never its id. */
export function cloudTagText(tag: string | null | undefined): string {
  const t = (tag ?? "").trim();
  return t ? t.toUpperCase() : UNKNOWN_CLOUD_TAG;
}

/**
 * The tag a project carries, or null for a local-only one (no tag, no "local" badge).
 * `status` is the last answer read; `unreachable` says the latest read failed, so a mapped
 * project's tag is then unknown, never synced. With no answer at all nothing is known about
 * which projects sync, so no tag is drawn: `☁ ?` never lands on a local-only project.
 * Pure so the four states are testable without a render.
 */
export function cloudTagFor(
  projectId: string,
  status: SyncStatus | undefined,
  unreachable = false,
  /** The project's row from the project-sync read; undefined when that read failed or was not made. */
  local?: LocalSyncProject,
): CloudTagModel | null {
  if (!status) return null;
  const p = status.projects.find((x) => x.project_id === projectId);
  if (!p || !p.mapped) return null;
  if (unreachable) {
    const label = `☁ ${cloudTagText(p.cloud_project_tag)}`;
    return { state: "unknown", label, tooltip: `Couldn't reach ${consoleName(status.cloud_url)} · state unknown` };
  }
  const cloud = cloudTagText(p.cloud_project_tag);
  const label = `☁ ${cloud}`;
  const org = status.org || "the org";
  const result = status.state === "refused" ? "refused" : p.last_push_result;
  const known = cloud !== UNKNOWN_CLOUD_TAG;
  if (result === "refused") {
    if (!known) return { state: "refused", label, tooltip: UNKNOWN_TAG_TOOLTIP };
    return { state: "refused", label, tooltip: `${org} refused the last push · no access to ${cloud}` };
  }
  // A first sync still moving (GRPH-2659). `done` and `refused` backfills fall through to the
  // push-based rules; no reading at all is not a 0% sync.
  const fill = backfillProgress(local);
  if (fill && fill.parked > 0 && fill.state !== "done" && fill.state !== "refused") {
    return { state: "syncing", label, tooltip: waitingText(fill), progress: fill.fraction, parked: true };
  }
  if (fill && fill.state === "running") {
    return { state: "syncing", label, tooltip: `First sync · ${sentText(fill)}`, progress: fill.fraction };
  }
  if (!known) {
    const state = result === "ok" && p.last_push_at ? "synced"
      : result === "unknown" || status.state === "unknown" ? "unknown" : "pending";
    return { state, label, tooltip: UNKNOWN_TAG_TOOLTIP };
  }
  if (result === "ok" && p.last_push_at) {
    return { state: "synced", label, tooltip: `Syncs to ${cloud} in ${org} · last push ${clock(p.last_push_at)}` };
  }
  if (result === "unknown" || status.state === "unknown") {
    return { state: "unknown", label, tooltip: `Couldn't reach ${consoleName(status.cloud_url)} · state unknown` };
  }
  return { state: "pending", label, tooltip: `Linked to ${cloud} in ${org} · not pushed yet` };
}

const TONE: Record<CloudTagState, { text: string; dot: string }> = {
  synced: { text: "text-fg-2", dot: "bg-[#5fd07a]" },
  // Pending is a hollow ring with a dashed border (Org Link.dc.html, the A6 tag states).
  pending: { text: "text-faint", dot: "border border-dashed border-muted bg-transparent" },
  unknown: { text: "text-faint", dot: "bg-muted" },
  refused: { text: "text-st-blocked", dot: "bg-st-blocked" },
  // Syncing draws its own ring with a progress arc (see ProgressRing).
  syncing: { text: "text-fg-2", dot: "" },
};

/** A lime (or amber when parked) ring whose arc is the share sent. */
function ProgressRing({ progress, parked }: { progress: number; parked: boolean }) {
  const r = 3.25;
  const c = 2 * Math.PI * r;
  const shown = Math.min(Math.max(progress, 0), 1);
  const color = parked ? "var(--color-st-review)" : "var(--color-accent)";
  return (
    <svg
      aria-hidden
      data-dot
      data-progress={Math.round(shown * 100)}
      viewBox="0 0 8 8"
      className="h-2 w-2 -rotate-90"
    >
      <circle cx="4" cy="4" r={r} fill="none" stroke={color} strokeOpacity={0.3} strokeWidth="1.5" />
      <circle
        cx="4"
        cy="4"
        r={r}
        fill="none"
        stroke={color}
        strokeWidth="1.5"
        strokeDasharray={`${shown * c} ${c}`}
      />
    </svg>
  );
}

/** A thin bar of the share sent, shared by Settings → Sync and the wizard's ④. Only drawn for
 *  a real reading: callers pass a fraction from `backfillProgress`, never one for unknown. */
export function SyncProgressBar({
  fraction,
  label,
  parked = false,
  className,
}: {
  fraction: number;
  label: string;
  parked?: boolean;
  className?: string;
}) {
  const pct = Math.round(Math.min(Math.max(fraction, 0), 1) * 100);
  return (
    <span
      role="progressbar"
      aria-label={label}
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={pct}
      className={cn("block h-1 w-full max-w-[220px] overflow-hidden rounded-full bg-line-2", className)}
    >
      <span className={cn("block h-full", parked ? "bg-st-review" : "bg-accent")} style={{ width: `${pct}%` }} />
    </span>
  );
}

export function CloudTagView({ model, className }: { model: CloudTagModel; className?: string }) {
  const tone = TONE[model.state];
  const tipId = React.useId();
  // The one-line tooltip shows on keyboard focus as well as on hover.
  const [open, setOpen] = React.useState(false);
  return (
    <span className="relative inline-flex flex-none">
      <span
        data-testid="cloud-tag"
        data-state={model.state}
        data-parked={model.parked ? "true" : undefined}
        data-tooltip={model.tooltip}
        tabIndex={0}
        aria-describedby={tipId}
        onMouseEnter={() => setOpen(true)}
        onMouseLeave={() => setOpen(false)}
        onFocus={() => setOpen(true)}
        onBlur={() => setOpen(false)}
        className={cn(
          "inline-flex items-center gap-1 rounded-[3px] font-mono text-[10px] uppercase outline-none focus-visible:ring-1 focus-visible:ring-accent",
          tone.text,
          className,
        )}
      >
        {model.state === "syncing" ? (
          <ProgressRing progress={model.progress ?? 0} parked={!!model.parked} />
        ) : (
          <span aria-hidden data-dot className={cn("box-border h-1.5 w-1.5 rounded-full", tone.dot)} />
        )}
        {model.label}
      </span>
      <span
        id={tipId}
        role="tooltip"
        hidden={!open}
        className="pointer-events-none absolute left-0 top-full z-50 mt-1 whitespace-nowrap rounded-[6px] border border-line-2 bg-surface-3 px-2 py-1 font-sans text-small normal-case text-fg-2 shadow-lg"
      >
        {model.tooltip}
      </span>
    </span>
  );
}

/** Read-only: it shows the last result and offers no action, so a non-admin sees the same tag. */
export function CloudTag({ projectId, className }: { projectId: string; className?: string }) {
  // A failed refetch keeps the last answer (react-query holds `data`), so mapped projects
  // turn unknown and local-only ones stay bare.
  const { data, isError, isLoading } = useSyncStatus();
  // The backfill lives on the box-admin project-sync read. A non-admin, or a failed read,
  // has no reading and keeps the push-based tag — never a 0% ring.
  const localQ = useSyncLocal(!!data?.can_link);
  const local = localQ.isError ? undefined : localQ.data?.local?.find((x) => x.project_id === projectId);
  if (isLoading) return null;
  const model = cloudTagFor(projectId, data, isError, local);
  return model ? <CloudTagView model={model} className={className} /> : null;
}

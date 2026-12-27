import { cn } from "@/lib/cn";

/**
 * Box Chip (PRD-144, Kit components): who runs a box, which box, and how fresh its sync is.
 *
 * Props only — it fetches nothing. Freshness is derived from what the caller passes:
 *   - `failing` wins: the box's latest push did not land.
 *   - no `syncedAt` is `unknown`, and unknown is never drawn as current — it gets the muted
 *     style and the words "Freshness unknown", never the synced colour.
 *   - otherwise `synced` while younger than `staleAfterMs`, `stale` once older.
 * Every state colour appears with its word.
 */
export type BoxFreshness = "synced" | "stale" | "failing" | "unknown";

export const DEFAULT_STALE_AFTER_MS = 15 * 60 * 1000;

export interface BoxChipProps {
  /** Engineer initials, e.g. "AC". Empty renders "?" rather than a blank face. */
  initials: string;
  /** Box name as the tracker stores it. */
  box: string;
  /** Last successful sync, as an ISO string or epoch ms. Null/undefined = never seen. */
  syncedAt?: string | number | null;
  /** The box's latest push failed. */
  failing?: boolean;
  /** Age past which a sync reads stale. */
  staleAfterMs?: number;
  /** Clock, for tests and for a page that renders many chips against one now. */
  now?: number;
  className?: string;
}

const LABEL: Record<BoxFreshness, string> = {
  synced: "Synced",
  stale: "Stale",
  failing: "Failing",
  unknown: "Freshness unknown",
};

const TONE: Record<BoxFreshness, string> = {
  synced: "text-st-done border-st-done/40",
  stale: "text-st-review border-st-review/40",
  failing: "text-st-blocked border-st-blocked/40",
  unknown: "text-face-undeclared border-face-undeclared/40",
};

function toMs(v: string | number): number {
  if (typeof v === "number") return v;
  // A zone-less server timestamp is UTC (SQLite hands columns back naive).
  const zoned = /(Z|[+-]\d{2}:?\d{2})$/.test(v);
  return new Date(zoned ? v : `${v}Z`).getTime();
}

export function boxFreshness(
  syncedAt: string | number | null | undefined,
  opts: { failing?: boolean; staleAfterMs?: number; now?: number } = {},
): BoxFreshness {
  if (opts.failing) return "failing";
  if (syncedAt === null || syncedAt === undefined || syncedAt === "") return "unknown";
  const t = toMs(syncedAt);
  if (!Number.isFinite(t)) return "unknown";
  const age = (opts.now ?? Date.now()) - t;
  return age > (opts.staleAfterMs ?? DEFAULT_STALE_AFTER_MS) ? "stale" : "synced";
}

export function BoxChip({ initials, box, syncedAt, failing, staleAfterMs, now, className }: BoxChipProps) {
  const state = boxFreshness(syncedAt, { failing, staleAfterMs, now });
  const label = LABEL[state];
  return (
    <span
      data-testid="box-chip"
      data-freshness={state}
      title={`${box} — ${label}`}
      className={cn(
        "inline-flex items-center gap-1.5 rounded-full border px-2 py-0.5 text-xs",
        TONE[state],
        className,
      )}
    >
      <span
        aria-hidden="true"
        className="grid h-4 w-4 place-items-center rounded-full bg-current/15 text-[9px] font-semibold uppercase"
      >
        {initials.trim().slice(0, 2) || "?"}
      </span>
      <span className="text-fg">{box}</span>
      <span data-testid="box-chip-freshness">{label}</span>
    </span>
  );
}

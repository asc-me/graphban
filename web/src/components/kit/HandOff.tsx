import { cn } from "@/lib/cn";
import {
  faceColor,
  modelFamily,
  modelVendor,
  UNDECLARED,
} from "@/lib/modelFamily";

/**
 * Hand-off (PRD-144, Kit components): builder face, arrow, reviewer face.
 *
 * Props only — it fetches nothing. The vendor of each side is derived from its
 * `vendor : model` pair the same way on every page (`lib/modelFamily.ts`).
 *   - No reviewer reads "no one yet" — never an empty face.
 *   - "same vendor" shows when both sides resolve to the same vendor. Two undeclared
 *     vendors are not a match: a missing field is not a company.
 */
export interface HandOffParty {
  /** Harness or vendor as the tracker stores it, e.g. "claude-code" or "anthropic". */
  vendor: string;
  /** Model as declared, e.g. "opus". */
  model: string;
  /** Who it is, e.g. an agent id. Shown in the title. */
  name?: string;
}

export interface HandOffProps {
  builder: HandOffParty;
  reviewer?: HandOffParty | null;
  className?: string;
}

/** True when both parties resolve to the same declared vendor. */
export function sameVendor(
  a: HandOffParty,
  b: HandOffParty | null | undefined,
): boolean {
  if (!b) return false;
  const va = modelVendor(a.vendor, a.model);
  const vb = modelVendor(b.vendor, b.model);
  return va !== UNDECLARED && va === vb;
}

function Face({
  party,
  role,
}: {
  party: HandOffParty;
  role: "builder" | "reviewer";
}) {
  const vendor = modelVendor(party.vendor, party.model);
  const family = modelFamily(party.vendor, party.model);
  const color = faceColor(party.vendor, party.model);
  const who = party.name ? `${party.name} — ` : "";
  return (
    <span
      data-testid={`hand-off-${role}`}
      data-vendor={vendor}
      title={`${role === "builder" ? "Builder" : "Reviewer"}: ${who}${vendor} · ${family}`}
      className="inline-flex items-center gap-1"
    >
      <span
        aria-hidden="true"
        className="grid h-4 w-4 place-items-center rounded-full text-[9px] font-semibold uppercase text-bg"
        style={{ backgroundColor: color }}
      >
        {family === UNDECLARED ? "?" : family.slice(0, 1)}
      </span>
      <span className="text-fg">{family}</span>
    </span>
  );
}

export function HandOff({ builder, reviewer, className }: HandOffProps) {
  const same = sameVendor(builder, reviewer);
  return (
    <span
      data-testid="hand-off"
      data-same-vendor={same ? "true" : "false"}
      className={cn("inline-flex items-center gap-1.5 text-xs", className)}
    >
      <Face party={builder} role="builder" />
      <span aria-label="hands off to" className="text-muted">
        →
      </span>
      {reviewer ? (
        <Face party={reviewer} role="reviewer" />
      ) : (
        <span data-testid="hand-off-no-reviewer" className="italic text-muted">
          no one yet
        </span>
      )}
      {same && (
        <span
          data-testid="hand-off-same-vendor"
          className="rounded-full border border-st-review/40 px-1.5 text-st-review"
        >
          same vendor
        </span>
      )}
    </span>
  );
}

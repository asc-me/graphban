import { cn } from "@/lib/cn";

import type { AgentFaceProps } from "./AgentFace";
import { ThemedAgentFace } from "./BotThemePanel";

/**
 * Ticket Chip (PRD-144, Kit components): face, ticket id, release letter, CRIT, bounce count,
 * box tag. Every part is optional and a part left out draws nothing — no placeholder.
 * Props only. A bounce count of 0 is no bounces, so it is left out too.
 */
export interface TicketChipProps {
  face?: AgentFaceProps | null;
  id?: string | null;
  release?: string | null;
  crit?: boolean;
  bounces?: number | null;
  box?: string | null;
  className?: string;
}

export function TicketChip({ face, id, release, crit, bounces, box, className }: TicketChipProps) {
  const bounced = typeof bounces === "number" && bounces > 0;
  return (
    <span
      data-testid="ticket-chip"
      className={cn(
        "inline-flex items-center gap-1.5 rounded-md border border-line px-1.5 py-0.5 text-xs",
        className,
      )}
    >
      {face && <ThemedAgentFace size={14} {...face} />}
      {id && (
        <span data-testid="ticket-chip-id" className="font-mono text-fg">
          {id}
        </span>
      )}
      {release && (
        <span
          data-testid="ticket-chip-release"
          title={`Release ${release}`}
          className="rounded-sm border border-line px-1 font-mono text-[10px] text-fg-2"
        >
          <span className="sr-only">release </span>
          {release}
        </span>
      )}
      {crit && (
        <span
          data-testid="ticket-chip-crit"
          className="rounded-sm border border-st-blocked/40 px-1 text-[10px] font-semibold text-st-blocked"
        >
          CRIT
        </span>
      )}
      {bounced && (
        <span
          data-testid="ticket-chip-bounces"
          title={`Bounced ${bounces} ${bounces === 1 ? "time" : "times"}`}
          className="text-st-review"
        >
          <span aria-hidden="true">↺</span>
          {bounces}
          <span className="sr-only"> {bounces === 1 ? "bounce" : "bounces"}</span>
        </span>
      )}
      {box && (
        <span data-testid="ticket-chip-box" className="rounded-full bg-surface-2 px-1.5 text-muted">
          <span className="sr-only">box </span>
          {box}
        </span>
      )}
    </span>
  );
}

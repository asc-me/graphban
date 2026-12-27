import { cn } from "@/lib/cn";

/**
 * Release Pips (PRD-144, Kit components): one pip per ticket a release waits for. A pip is
 * filled once its ticket is done. Props only. No tickets draws the words, not an empty row.
 */
export interface ReleasePipTicket {
  id: string;
  done?: boolean;
}

export interface ReleasePipsProps {
  tickets: ReleasePipTicket[];
  className?: string;
}

export function ReleasePips({ tickets, className }: ReleasePipsProps) {
  const done = tickets.filter((t) => t.done).length;
  const label =
    tickets.length === 0
      ? "Waits for no tickets"
      : `Waits for ${tickets.length} ${tickets.length === 1 ? "ticket" : "tickets"}, ${done} done`;
  if (tickets.length === 0) {
    return (
      <span data-testid="release-pips" data-count={0} className={cn("text-xs text-muted", className)}>
        waits for no tickets
      </span>
    );
  }
  return (
    <span
      role="img"
      aria-label={label}
      title={label}
      data-testid="release-pips"
      data-count={tickets.length}
      className={cn("inline-flex items-center gap-0.5", className)}
    >
      {tickets.map((t) => (
        <span
          key={t.id}
          data-testid="release-pip"
          data-ticket={t.id}
          data-done={t.done ? "true" : "false"}
          className={cn(
            "h-1.5 w-1.5 rounded-full border",
            t.done ? "border-st-done bg-st-done" : "border-muted bg-transparent",
          )}
        />
      ))}
    </span>
  );
}

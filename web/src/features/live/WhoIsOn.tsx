import { formatCount } from "@/lib/format";
import type { LiveUser } from "@/lib/types";

/**
 * Who is on now (GRPH-3526, PRD GRPH-P164 "Project chips and header"): online people as
 * initials, each named for screen readers, and the number of agents online from the board's
 * one live count. Unattributed calls are not a person, so that bucket has no initials.
 */
export function WhoIsOn({ users, onlineAgents }: { users: LiveUser[]; onlineAgents: number }) {
  const people = users
    .filter((u) => u.user_id !== null && u.online > 0)
    .map((u) => ({
      id: String(u.user_id),
      label: u.label,
      initials: initialsFor(u),
    }));
  return (
    <div
      data-testid="who-is-on"
      aria-label="Who is on now"
      className="flex shrink-0 flex-wrap items-center gap-x-2 gap-y-1 text-body text-muted-2"
    >
      <span className="inline-flex items-center gap-1.5">
        <span aria-hidden="true" className="h-[7px] w-[7px] rounded-full bg-accent" />
        On now
      </span>
      {people.length > 0 && (
        <span className="flex items-center" data-testid="who-is-on-people">
          {people.map((p) => (
            <span
              key={p.id}
              data-testid="who-is-on-person"
              role="img"
              aria-label={p.label}
              title={p.label}
              className="-mr-1 inline-flex h-5 w-5 items-center justify-center rounded-full border-[1.5px] border-bg bg-surface-3 text-meta font-semibold text-fg last:mr-0"
            >
              <span aria-hidden="true">{p.initials}</span>
              <span className="sr-only">{p.label}</span>
            </span>
          ))}
        </span>
      )}
      <span className="ml-0.5">
        {formatCount(people.length)} {people.length === 1 ? "person" : "people"} ·{" "}
        <span data-testid="live-online" className="font-mono text-small text-muted">
          {formatCount(onlineAgents)} online {onlineAgents === 1 ? "agent" : "agents"}
        </span>
      </span>
    </div>
  );
}

/** Initials as the profile stores them; a person without any still reads as a person. */
function initialsFor(u: LiveUser): string {
  const saved = u.initials.trim();
  if (saved) return saved;
  const parts = u.label.trim().split(/\s+/).filter(Boolean);
  if (parts.length === 0) return "?";
  return parts
    .slice(0, 2)
    .map((p) => p[0]!.toUpperCase())
    .join("");
}

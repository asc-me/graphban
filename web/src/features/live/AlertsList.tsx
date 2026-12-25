import type { AlertRow, LiveRoom } from "@/lib/types";

import { type RoomTicket, roomTickets } from "./liveUtils";

/** Each notice kind's own word. A notice is neither group: the alerts read does not say
 *  whether an unstick seat is live on a stuck drain, so no notice is called handled. */
const NOTICE_WORD: Record<AlertRow["kind"], string> = {
  response_needed: "Needs a person",
  drain_drained: "Drain drained",
  drain_stalled: "Drain stalled",
  drain_stuck: "Drain stuck",
  watcher_cap: "Watcher cap",
  watcher_refused: "Watcher refused",
  watcher_notice: "Watcher notice",
};

/** Alerts that need a person in projects with no room in the filter (GRPH-2940). The chat
 *  header and the alerts header both count these. */
export function outsideNeedsPerson(
  rooms: LiveRoom[],
  alerts: AlertRow[],
): number {
  const inFilter = new Set(rooms.map((r) => r.project_id));
  return alerts.filter(
    (a) => !inFilter.has(a.project) && a.kind === "response_needed",
  ).length;
}

interface HeldQuestion {
  room: LiveRoom;
  ticket: RoomTicket;
}

/** Every ticket in the filter's rooms whose `question_state` is `state`, once per room. */
function ticketsIn(
  rooms: LiveRoom[],
  state: "checking" | "response_needed",
): HeldQuestion[] {
  const out: HeldQuestion[] = [];
  for (const room of rooms) {
    const seen = new Set<string>();
    for (const ticket of roomTickets(room.board)) {
      if (ticket.questionState !== state || seen.has(ticket.id)) continue;
      seen.add(ticket.id);
      out.push({ room, ticket });
    }
  }
  return out;
}

function TicketRow({
  q,
  group,
  onTicket,
}: {
  q: HeldQuestion;
  group: "person" | "handled";
  onTicket: (id: string) => void;
}) {
  return (
    <li
      data-testid="alert-ticket"
      data-ticket={q.ticket.id}
      data-group={group}
      data-project={q.room.project_id}
      className="text-[11.5px]"
    >
      <button
        type="button"
        onClick={() => onTicket(q.ticket.id)}
        aria-label={`Filter the stream to ${q.ticket.id}`}
        className="font-mono text-fg-2 underline decoration-dotted hover:text-fg"
      >
        {q.ticket.id}
      </button>{" "}
      <span className="text-faint">{q.room.name}</span>{" "}
      <span className="text-fg-2">{q.ticket.title}</span>
    </li>
  );
}

/**
 * The side panel's alerts (GRPH-2941, PRD GRPH-P144 "Live side panel"), in two groups:
 * needs a person — an alert that is `response_needed`, or a held ticket whose `question_state`
 * is `response_needed` — and being handled — a held ticket whose `question_state` is
 * `checking`. Every other alert is a notice under its own word.
 *
 * Only the filter's rooms count, hidden rooms included: hiding a room hides its stages, never
 * what needs a person. A project outside the filter has no row; its alerts that need a
 * person are counted in a badge instead (GRPH-2940). The shell's bell is not this list.
 */
export function AlertsList({
  rooms,
  alerts,
  onTicket,
}: {
  rooms: LiveRoom[];
  alerts: AlertRow[];
  onTicket: (id: string) => void;
}) {
  const names = new Map(rooms.map((r) => [r.project_id, r.name]));
  const mine = alerts.filter((a) => names.has(a.project));
  const outside = outsideNeedsPerson(rooms, alerts);
  const personAlerts = mine.filter((a) => a.kind === "response_needed");
  const notices = mine.filter((a) => a.kind !== "response_needed");
  // A ticket an alert already names is that alert's row, not a second one.
  const named = new Set(
    personAlerts.flatMap((a) => [a.ticket, a.wait].filter(Boolean) as string[]),
  );
  const personTickets = ticketsIn(rooms, "response_needed").filter(
    (q) => !named.has(q.ticket.id),
  );
  const handled = ticketsIn(rooms, "checking");
  const nothing =
    mine.length === 0 && personTickets.length === 0 && handled.length === 0;

  return (
    <section
      aria-label="Alerts"
      className="rounded-[11px] border border-line-2 bg-surface-2 p-3.5"
    >
      <div className="flex items-center gap-2">
        <h2 className="text-[13px] font-semibold">Alerts</h2>
        {outside > 0 && (
          <span
            data-testid="alerts-outside-filter"
            className="rounded-md border border-st-blocked/40 px-1.5 py-0.5 text-small text-st-blocked"
          >
            {outside} {outside === 1 ? "needs" : "need"} a person outside the
            filter
          </span>
        )}
      </div>
      {nothing ? (
        <p className="mt-1.5 text-[11.5px] text-faint">None in the filter.</p>
      ) : (
        <>
          <section aria-label="Needs a person" className="mt-2">
            <h3 className="text-small font-medium text-st-blocked">
              Needs a person
            </h3>
            {personAlerts.length === 0 && personTickets.length === 0 ? (
              <p className="mt-0.5 text-[11.5px] text-faint">
                No one is waiting on a person.
              </p>
            ) : (
              <ul className="mt-1 space-y-1">
                {personAlerts.map((a) => (
                  <li
                    key={a.id}
                    data-testid="live-alert"
                    data-project={a.project}
                    data-kind={a.kind}
                    className="text-[11.5px]"
                  >
                    <span className="text-faint">{names.get(a.project)}</span>{" "}
                    <span className="text-fg-2">{a.title || a.question}</span>
                  </li>
                ))}
                {personTickets.map((q) => (
                  <TicketRow
                    key={`${q.room.project_id}:${q.ticket.id}`}
                    q={q}
                    group="person"
                    onTicket={onTicket}
                  />
                ))}
              </ul>
            )}
          </section>
          <section aria-label="Being handled" className="mt-2">
            <h3 className="text-small font-medium text-fg-2">Being handled</h3>
            {handled.length === 0 ? (
              <p className="mt-0.5 text-[11.5px] text-faint">
                No agent is checking context.
              </p>
            ) : (
              <ul className="mt-1 space-y-1">
                {handled.map((q) => (
                  <TicketRow
                    key={`${q.room.project_id}:${q.ticket.id}`}
                    q={q}
                    group="handled"
                    onTicket={onTicket}
                  />
                ))}
              </ul>
            )}
          </section>
          {notices.length > 0 && (
            <section aria-label="Notices" className="mt-2">
              <h3 className="text-small font-medium text-muted">Notices</h3>
              <ul className="mt-1 space-y-1">
                {notices.map((a) => (
                  <li
                    key={a.id}
                    data-testid="live-alert"
                    data-project={a.project}
                    data-kind={a.kind}
                    className="text-[11.5px]"
                  >
                    <span className="text-muted">
                      {NOTICE_WORD[a.kind] ?? a.kind}
                    </span>{" "}
                    <span className="text-faint">{names.get(a.project)}</span>{" "}
                    <span className="text-fg-2">{a.title || a.question}</span>
                  </li>
                ))}
              </ul>
            </section>
          )}
        </>
      )}
    </section>
  );
}

import * as React from "react";

import { STAGE_LABEL } from "@/components/kit/StageStrip";
import type { FleetOverview, LiveAgent, LiveFeed, LiveRoom, LiveStage } from "@/lib/types";

import {
  ageLabel,
  dispatches,
  flattenAgents,
  heldBackClusters,
  heldLabel,
  heldRows,
  latestDispatch,
  onlinePlanners,
  plannerDecisions,
  plannerQueue,
  roomTickets,
} from "./liveUtils";

const DECISION_LIMIT = 5;

/**
 * The planner line above the rooms (GRPH-3522, PRD GRPH-P164 "Planner line"): its mark, the
 * queued ticket count across projects, and the latest dispatch in words. "Planner detail"
 * opens three lists — allocated, latest decisions from the project feed, and held back with
 * reasons. With no planner online the line says so and claims no queue of its own.
 */
export function PlannerStrip({
  rooms,
  feed,
  fleet,
  servedAt = "",
}: {
  rooms: LiveRoom[];
  /** The project's feed, already read for the side panel: no extra read for decisions. */
  feed?: LiveFeed;
  fleet?: FleetOverview;
  servedAt?: string;
}) {
  const [open, setOpen] = React.useState(false);
  const planners = onlinePlanners(rooms);
  const primary = planners[0] ?? null;
  const more = Math.max(0, planners.length - 1);
  const queue = plannerQueue(rooms);
  const latest = latestDispatch(rooms);
  const agentById = new Map<string, LiveAgent>();
  const stageByItem = new Map<string, LiveStage>();
  for (const r of rooms) {
    for (const { agent } of flattenAgents(r.board.users)) {
      if (!agentById.has(agent.id)) agentById.set(agent.id, agent);
    }
    for (const t of roomTickets(r.board, r.unheld)) {
      if (t.stage && !stageByItem.has(t.id)) stageByItem.set(t.id, t.stage);
    }
  }
  const allocated = dispatches(rooms)
    .slice()
    .sort(
      (a, b) =>
        (Date.parse(b.row.created_at ?? "") || 0) - (Date.parse(a.row.created_at ?? "") || 0),
    );
  const decisions = plannerDecisions(feed?.rows ?? []).slice(0, DECISION_LIMIT);
  const held = rooms.flatMap((r) => heldRows(r.board).map((h) => ({ ...h, project: r.name })));
  const clusters = heldBackClusters(fleet);
  const shortAge = (at: string | null) =>
    at ? ageLabel(at, servedAt).replace(/ ago$/, "") : "";

  return (
    <section
      aria-label="Planner strip"
      data-testid="planner-strip"
      className="rounded-[11px] border border-line-2 bg-surface-2 px-3.5 py-2"
    >
      <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
        {primary ? (
          <>
            <span
              data-testid="planner-mark"
              aria-hidden="true"
              className="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-full bg-[#b794f6] font-mono text-xs font-semibold text-[#1c1630] ring-4 ring-[#b794f6]/25"
            >
              P
            </span>
            <span className="text-[13px] font-semibold">Planner</span>
            <span data-testid="planner-name" className="font-mono text-small text-fg-2">
              {primary.label || primary.id}
            </span>
            {more > 0 && (
              <span data-testid="planner-more" className="text-small text-faint">
                and {more} more
              </span>
            )}
            <span data-testid="planner-presence" aria-hidden="true" className="flex items-center gap-1">
              {Array.from({ length: 5 }, (_, i) => (
                <span
                  key={i}
                  className={
                    i === 0
                      ? "h-2.5 w-2.5 rounded-[2px] bg-[#c4b5fd]"
                      : "h-2.5 w-2.5 rounded-[2px] bg-[#3a3150]"
                  }
                />
              ))}
            </span>
            <span data-testid="planner-queue" className="text-small text-muted">
              {queue.tickets} {queue.tickets === 1 ? "ticket" : "tickets"} queued across{" "}
              {queue.projects} {queue.projects === 1 ? "project" : "projects"}
            </span>
            <span data-testid="planner-priority" className="font-mono text-small text-[#b794f6]">
              Dispatching by priority and free seats
            </span>
          </>
        ) : (
          <span data-testid="planner-none" className="text-small text-muted">
            No planner online.
          </span>
        )}
      </div>

      <div className="mt-1 flex items-center gap-3">
        <div
          data-testid="planner-latest-dispatch"
          className="min-w-0 font-mono text-small text-st-unstick"
        >
          {latest
            ? `Latest dispatch: ${latest.by} sent to ${latest.row.item}`
            : "No dispatch recorded."}
        </div>
        <button
          type="button"
          aria-expanded={open}
          aria-controls="planner-detail"
          onClick={() => setOpen((o) => !o)}
          className="ml-auto shrink-0 rounded-lg border border-control px-2.5 py-1 text-[12px] text-muted hover:border-control-hover hover:text-fg-2"
        >
          {open ? "Hide planner detail" : "Planner detail"}
        </button>
      </div>

      {open && (
        <div
          id="planner-detail"
          data-testid="planner-detail"
          className="mt-2.5 grid gap-3 border-t border-line-2 pt-2.5 md:grid-cols-3"
        >
          <section aria-label="Allocated">
            <h3 className="font-mono text-[10px] uppercase tracking-wide text-faint">Allocated</h3>
            {allocated.length === 0 ? (
              <p className="mt-1.5 text-small text-faint">No open allocations.</p>
            ) : (
              <ul className="mt-1.5 space-y-0.5">
                {allocated.map(({ row, project }) => {
                  const agent = row.agent_id ? agentById.get(row.agent_id) ?? null : null;
                  const stage = stageByItem.get(row.item);
                  return (
                    <li
                      key={row.id}
                      data-testid="planner-allocated"
                      className="text-small text-muted"
                    >
                      <span className={row.agent_id ? "text-fg-2" : "italic text-faint"}>
                        {row.agent_id ? agent?.label || row.agent_id : "unassigned"}
                      </span>
                      {agent?.model && <span className="text-faint"> ({agent.model})</span>}{" "}
                      <span className="font-mono text-fg">{row.item}</span>{" "}
                      <span className="text-faint">
                        {project}
                        {stage ? ` · ${STAGE_LABEL[stage]}` : ""}
                      </span>
                    </li>
                  );
                })}
              </ul>
            )}
          </section>

          <section aria-label="Latest decisions">
            <h3 className="font-mono text-[10px] uppercase tracking-wide text-faint">Decisions</h3>
            {decisions.length === 0 ? (
              <p className="mt-1.5 text-small text-faint">No planner decisions in the feed.</p>
            ) : (
              <ul className="mt-1.5 space-y-0.5">
                {decisions.map(({ row, verb }) => (
                  <li
                    key={row.id}
                    data-testid="planner-decision"
                    data-verb={verb ?? "unknown"}
                    className="flex items-baseline justify-between gap-3 text-small text-muted"
                  >
                    <span className="min-w-0">
                      <span className="font-mono text-[10px] uppercase text-[#b794f6]">
                        {verb ?? row.tool}
                      </span>{" "}
                      <span className="text-fg">{row.target || row.tool}</span>
                    </span>
                    {row.at && (
                      <span className="shrink-0 font-mono text-faint">
                        {shortAge(row.at)}
                      </span>
                    )}
                  </li>
                ))}
              </ul>
            )}
          </section>

          <section aria-label="Held back">
            <h3 className="font-mono text-[10px] uppercase tracking-wide text-faint">Held back</h3>
            {held.length === 0 && clusters.length === 0 ? (
              <p className="mt-1.5 text-small text-faint">Nothing held back.</p>
            ) : (
              <ul className="mt-1.5 space-y-0.5">
                {held.map((h, i) => (
                  <li
                    key={`${h.project}:${h.drain}:${h.item ?? i}`}
                    data-testid="planner-held"
                    className="text-small text-muted"
                  >
                    {h.item === null ? (
                      <>
                        <span className="text-fg-2">{h.drain}</span>: not reported
                      </>
                    ) : (
                      <>
                        <span className="font-mono text-fg">{h.item}</span>{" "}
                        {heldLabel(h.kind, h.detail).text}
                        {heldLabel(h.kind, h.detail).kind && (
                          <span className="text-faint"> ({heldLabel(h.kind, h.detail).kind})</span>
                        )}
                      </>
                    )}{" "}
                    <span className="text-faint">{h.project}</span>
                  </li>
                ))}
                {clusters.map((c, i) => (
                  <li
                    key={`cluster-${i}`}
                    data-testid="planner-cluster"
                    className="text-small text-muted"
                  >
                    <span className="font-mono text-fg-2">{c.areas.join(", ") || "—"}</span> held by{" "}
                    {c.held_by}
                    {c.blocked_on && (
                      <span className="text-st-blocked"> · collides on {c.blocked_on}</span>
                    )}
                  </li>
                ))}
              </ul>
            )}
          </section>
        </div>
      )}
    </section>
  );
}

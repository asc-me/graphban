import { STAGE_LABEL } from "@/components/kit/StageStrip";
import type { TicketStatusState } from "@/components/kit/TicketStatus";
import { LIVE_STAGES } from "@/lib/types";
import type { LiveUnheld, FleetOverview, LiveAgent, LiveBoard, LiveDelegationRow, LiveFeedRow, LiveFileKind, LiveFileState, LiveRoomProgress, LiveRoomPrd, LiveStage, LiveUser } from "@/lib/types";

/** Same mapping as Fleet: role colour is the status that role produces. */
export const ROLE_TONE: Record<string, string> = {
  planner: "text-[#b794f6] border-[#b794f6]/40",
  worker: "text-[color:var(--color-st-in_progress)] border-[color:var(--color-st-in_progress)]/40",
  reviewer: "text-[color:var(--color-st-review)] border-[color:var(--color-st-review)]/40",
  "all-in-one": "text-muted border-line-2",
};

export const PLANNER_TOOLS = new Set([
  "propose_allocation",
  "assign_role",
  "delegate",
  "collision_clusters",
  "claim_cluster",
  "mint_enrolment",
  "retire_wave",
  "fleet_status",
  "claim_next",
  "next_cluster",
]);

export type PlannerVerb = "allocate" | "hold" | "re-task" | "split";

export type TicketDotKind = "read" | "write" | "review" | "reported" | "planner" | "refused";

export type StreamFilter = "all" | "writes" | "reads" | "planner" | "failures";

export const STREAM_FILTERS: StreamFilter[] = ["all", "writes", "reads", "planner", "failures"];

export interface FlatAgent {
  agent: LiveAgent;
  userLabel: string;
}

export interface TicketLane {
  id: string;
  title: string;
  status: string;
  holderId: string | null;
  holderLabel: string | null;
  lastEvent: string | null;
  dots: { kind: TicketDotKind; at: string | null; tool: string }[];
}

/** Age against the payload clock (D6), not the browser clock. */
export function ageLabel(at: string | null, servedAt: string): string {
  if (!at) return "no heartbeat yet";
  const then = Date.parse(/(Z|[+-]\d{2}:?\d{2})$/.test(at) ? at : `${at}Z`);
  const now = Date.parse(/(Z|[+-]\d{2}:?\d{2})$/.test(servedAt) ? servedAt : `${servedAt}Z`);
  if (Number.isNaN(then) || Number.isNaN(now)) return "no heartbeat yet";
  const s = Math.max(0, Math.floor((now - then) / 1000));
  if (s < 60) return `${s}s ago`;
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  return `${Math.floor(s / 86400)}d ago`;
}

export function durationLabel(s: number): string {
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  if (s < 86400) return `${Math.floor(s / 3600)}h`;
  return `${Math.floor(s / 86400)}d`;
}

export function flattenAgents(users: LiveUser[]): FlatAgent[] {
  const out: FlatAgent[] = [];
  for (const u of users) {
    for (const a of u.agents) {
      out.push({ agent: a, userLabel: u.label });
    }
  }
  return out;
}

export function agentActivity(a: LiveAgent, servedAt: string): string {
  if (a.status_state === "reported" && a.status?.text) return a.status.text;
  if (a.call_state === "never" || !a.last_call) return "no calls recorded";
  const age = ageLabel(a.last_call.at, servedAt);
  return `${a.last_call.tool}${a.last_call.target ? ` · ${a.last_call.target}` : ""} · ${age}`;
}

export function plannerVerb(tool: string): PlannerVerb | null {
  if (tool === "delegate" || tool === "assign_role" || tool === "propose_allocation" || tool === "claim_next" || tool === "next_cluster") {
    return "allocate";
  }
  if (tool === "release_item") return "hold";
  if (tool === "bounce") return "re-task";
  if (tool === "decompose_prd") return "split";
  return null;
}

export function dotKind(row: LiveFeedRow): TicketDotKind {
  if (row.source === "reported") return "reported";
  if (!row.ok) return "refused";
  if (PLANNER_TOOLS.has(row.tool)) return "planner";
  if (row.tool === "sign_off" || row.tool === "bounce" || row.tool === "claim_review") return "review";
  if (row.write) return "write";
  return "read";
}

const DOT_COLOUR: Record<TicketDotKind, string> = {
  read: "bg-muted",
  write: "bg-st-in_progress",
  review: "bg-st-review",
  reported: "bg-surface-3 border border-line-2",
  planner: "bg-[#b794f6]",
  refused: "bg-st-blocked",
};

export function dotClass(kind: TicketDotKind): string {
  return DOT_COLOUR[kind] ?? "bg-faint";
}

export function matchesStreamFilter(r: LiveFeedRow, f: StreamFilter): boolean {
  if (f === "all") return true;
  if (f === "failures") return !r.ok;
  if (f === "planner") return PLANNER_TOOLS.has(r.tool);
  if (r.source === "reported") return f === "writes";
  return f === "writes" ? r.write : !r.write;
}

export interface LiveKpis {
  online: number;
  touchesPerMinute: number | null;
  plannerCalls: number;
  refused: number;
}

export function computeKpis(board: LiveBoard, flat: FlatAgent[]): LiveKpis {
  const online = board.online_agents;
  const windowMin = board.window_seconds > 0 ? board.window_seconds / 60 : null;
  const touches = flat.reduce((n, { agent }) => n + (agent.calls_in_window || 0), 0);
  const touchesPerMinute = windowMin ? Math.round((touches / windowMin) * 10) / 10 : null;
  const plannerCalls = flat.reduce((n, { agent }) => {
    if (agent.role !== "planner" && agent.role !== "all-in-one") return n;
    return n + (agent.calls_in_window || 0);
  }, 0);
  const refused = flat.filter(({ agent }) => agent.last_call && !agent.last_call.ok).length;
  return { online, touchesPerMinute, plannerCalls, refused };
}

const LANE_WINDOW_MS = 10 * 60 * 1000;

export function buildTicketLanes(flat: FlatAgent[], servedAt: string, feedRows: LiveFeedRow[]): TicketLane[] {
  const now = Date.parse(/(Z|[+-]\d{2}:?\d{2})$/.test(servedAt) ? servedAt : `${servedAt}Z`);
  const cutoff = now - LANE_WINDOW_MS;
  const byItem = new Map<string, TicketLane>();

  for (const { agent } of flat) {
    for (const h of agent.holdings) {
      if (!h.id) continue;
      const existing = byItem.get(h.id);
      if (!existing) {
        byItem.set(h.id, {
          id: h.id,
          title: h.title,
          status: h.status,
          holderId: agent.id,
          holderLabel: agent.label || agent.id,
          lastEvent: null,
          dots: [],
        });
      }
    }
  }

  for (const row of feedRows) {
    const target = row.target?.split(/\s+/)[0] ?? "";
    if (!target || !byItem.has(target)) continue;
    const atMs = row.at ? Date.parse(/(Z|[+-]\d{2}:?\d{2})$/.test(row.at) ? row.at : `${row.at}Z`) : NaN;
    if (Number.isNaN(atMs) || atMs < cutoff) continue;
    const lane = byItem.get(target)!;
    lane.dots.push({ kind: dotKind(row), at: row.at, tool: row.tool });
    lane.lastEvent = `${row.tool}${row.target ? ` · ${row.target}` : ""}`;
  }

  for (const { agent } of flat) {
    const call = agent.last_call;
    if (!call?.at || !call.target) continue;
    const itemId = call.target.split(/\s+/)[0];
    const lane = byItem.get(itemId);
    if (!lane) continue;
    const atMs = Date.parse(/(Z|[+-]\d{2}:?\d{2})$/.test(call.at) ? call.at : `${call.at}Z`);
    if (Number.isNaN(atMs) || atMs < cutoff) continue;
    if (!lane.lastEvent) {
      lane.lastEvent = `${call.tool} · ${call.target}`;
    }
    if (lane.dots.length === 0) {
      lane.dots.push({
        kind: call.ok ? (PLANNER_TOOLS.has(call.tool) ? "planner" : call.tool.includes("sign") ? "review" : "read") : "refused",
        at: call.at,
        tool: call.tool,
      });
    }
  }

  return [...byItem.values()].sort((a, b) => a.id.localeCompare(b.id));
}

export function heldBackClusters(fleet: FleetOverview | undefined) {
  return (fleet?.clusters ?? []).filter((c) => c.held_by);
}

export interface FeedRun { row: LiveFeedRow; count: number; last: LiveFeedRow }

export function fileStateCopy(state: LiveFileState): string {
  if (state === "unreserved") return "holds work with no area lease";
  return state;
}

export function fileKindCopy(kind: LiveFileKind): string {
  if (kind === "declared") return "declared on item, not reserved";
  if (kind === "reported") return "reported by agent, not reserved";
  return kind;
}

export function delegationCopy(r: LiveDelegationRow): string {
  const age = r.age_seconds != null ? ` · ${durationLabel(r.age_seconds)} ago` : "";
  switch (r.state) {
    case "open":
      return `open, requested ${r.requested_tier}${age}`;
    case "expired":
      return `expired, nothing claimed · requested ${r.requested_tier}${age}`;
    case "claimed":
      return `claimed by ${r.agent_id ?? "?"} (${tierCopy(r)})${age}`;
    case "finished":
      return `${outcomeCopy(r.outcome)} · ${r.agent_id ?? "?"} (${tierCopy(r)})`;
    case "closed":
      return r.closed_reason === "superseded"
        ? `superseded by ${r.closed_by ?? "another agent"}`
        : "withdrawn";
  }
}

function tierCopy(r: LiveDelegationRow): string {
  const model = r.declared_model ? `, ${r.declared_model}` : "";
  if (r.declared_tier === "undeclared" || !r.declared_tier) {
    return `requested ${r.requested_tier}, undeclared${model}`;
  }
  if (r.mismatch) {
    return `requested ${r.requested_tier}, declared ${r.declared_tier}${model}`;
  }
  return `${r.declared_tier}${model}`;
}

function outcomeCopy(o: LiveDelegationRow["outcome"]): string {
  switch (o) {
    case "signed_off": return "signed off";
    case "bounced": return "bounced";
    case "blocked": return "blocked";
    case "released": return "released";
    default: return "finished";
  }
}

export function collapseRuns(rows: LiveFeedRow[]): FeedRun[] {
  const out: FeedRun[] = [];
  for (const r of rows) {
    const prev = out[out.length - 1];
    if (
      prev
      && r.source === "observed"
      && prev.row.source === "observed"
      && prev.row.tool === r.tool
      && prev.row.target === r.target
      && prev.row.ok === r.ok
    ) {
      prev.count += 1;
      prev.last = r;
      continue;
    }
    out.push({ row: r, count: 1, last: r });
  }
  return out;
}

// ── Live rooms (GRPH-2937, PRD GRPH-P144 "Live rooms") ────────────────────────────────────
// A room is one project's board read as stages. Stage is derived by the server and only read
// here; the room never recomputes it from status.

/** One ticket in a room: a held ticket with its holder, deduplicated across agents. */
export interface RoomTicket {
  id: string;
  title: string;
  status: string;
  stage: LiveStage | null;
  /** False for a ticket no agent holds (GRPH-3404): no holder, no face. */
  held: boolean;
  holderId: string;
  holderLabel: string;
  vendor: string;
  model: string;
  /** The agent holding the build lease when it is on a board in the read; otherwise the
   *  builder the item records (GRPH-3119), which may have exited. Null only when neither. */
  builder: RoomParty | null;
  /** The agent holding the review claim; null when no reviewer has claimed it. */
  reviewer: RoomParty | null;
  bounces: number;
  escalated: boolean;
  blocked: boolean;
  questionState: "checking" | "response_needed" | null;
  sortOrder: number | null;
  number: number | null;
  prd: string | null;
  line: string | null;
  kind: string | null;
}

/** One side of a hand-off: who, and the `vendor : model` pair the kit derives a face from. */
export interface RoomParty {
  id: string;
  label: string;
  vendor: string;
  model: string;
}

/** The face colour a ticket's kind gives its holder (GRPH-3403): `fix` is the bug colour,
 *  `feature` the feature colour; a `chore` or no kind is neutral, never the model's colour. */
export function ticketFaceFill(kind: string | null): { issueType?: "bug" | "feature"; color?: string } {
  if (kind === "fix") return { issueType: "bug" };
  if (kind === "feature") return { issueType: "feature" };
  return { color: "var(--color-faint)" };
}

/** The trailing number of a key (`CORE-12` → 12), for a server that does not send `number`. */
function keyNumber(id: string): number | null {
  const m = /(\d+)$/.exec(id);
  return m ? Number(m[1]) : null;
}

/** The builder a holding records (`built_by`), as a hand-off party; null when it has none. */
function recordedBuilder(h: LiveAgent["holdings"][number]): RoomParty | null {
  const b = h.builder;
  if (!b) return null;
  return {
    id: b.id,
    label: b.label || b.key,
    vendor: b.vendor || "undeclared",
    model: b.model || "undeclared",
  };
}

/** Every ticket held on a board, once. A ticket held by two agents (a builder and its
 *  reviewer) appears once: the builder is its holder, and the reviewer rides along for the
 *  Hand-off. A ticket only a reviewer holds on this board takes its builder from the item's
 *  record (GRPH-3119) — a fleet builder exits once it hands off — and has none only when
 *  the item records none. */
export function roomTickets(board: LiveBoard, unheld?: LiveUnheld | null): RoomTicket[] {
  const seen = new Map<string, RoomTicket>();
  for (const u of board.users) {
    for (const a of u.agents) {
      const party: RoomParty = {
        id: a.id,
        label: a.label,
        vendor: a.vendor ?? "undeclared",
        model: a.model ?? "undeclared",
      };
      for (const h of a.holdings) {
        const review = h.hold === "review";
        const prior = seen.get(h.id);
        if (prior) {
          if (review) {
            prior.reviewer ??= party;
          } else if (!prior.builder || prior.holderId !== prior.builder.id) {
            // The first row seen was the reviewer's; the builder takes over as holder.
            prior.builder = party;
            prior.holderId = party.id;
            prior.holderLabel = party.label;
            prior.vendor = party.vendor;
            prior.model = party.model;
          }
          continue;
        }
        seen.set(h.id, {
          id: h.id,
          title: h.title,
          status: h.status,
          stage: h.stage ?? null,
          held: true,
          holderId: a.id,
          holderLabel: a.label,
          vendor: party.vendor,
          model: party.model,
          builder: review ? recordedBuilder(h) : party,
          reviewer: review ? party : null,
          bounces: h.bounces ?? 0,
          escalated: !!h.escalated,
          blocked: !!h.blocked,
          questionState: h.question_state ?? null,
          sortOrder: h.sort_order ?? null,
          number: h.number ?? keyNumber(h.id),
          prd: h.prd ?? null,
          line: h.line ?? null,
          kind: h.kind ?? null,
        });
      }
    }
  }
  // GRPH-3404: tickets nobody holds. A held ticket is never also drawn unheld.
  for (const u of unheld?.tickets ?? []) {
    if (seen.has(u.id)) continue;
    seen.set(u.id, {
      id: u.id,
      title: u.title,
      status: u.status,
      stage: u.stage ?? null,
      held: false,
      holderId: "",
      holderLabel: "",
      vendor: "undeclared",
      model: "undeclared",
      builder: null,
      reviewer: null,
      bounces: 0,
      escalated: false,
      blocked: !!u.blocked,
      questionState: u.question_state ?? null,
      sortOrder: u.sort_order ?? null,
      number: u.number ?? keyNumber(u.id),
      prd: u.prd ?? null,
      line: u.line ?? null,
      kind: u.kind ?? null,
    });
  }
  return [...seen.values()];
}

/** Unheld tickets at a stage that the cap left out of the list: `total` less backlog (never
 *  listed) less what is listed. 0 from a server that sends no totals. */
export function unheldMore(unheld: LiveUnheld | null | undefined, stage: LiveStage): number {
  const t = unheld?.totals?.[stage];
  if (!t) return 0;
  const listed = (unheld?.tickets ?? []).filter((x) => x.stage === stage).length;
  return Math.max(0, t.total - t.backlog - listed);
}

/** Backlog tickets at a stage: counted, never listed. */
export function unheldBacklog(unheld: LiveUnheld | null | undefined, stage: LiveStage): number {
  return unheld?.totals?.[stage]?.backlog ?? 0;
}

/** Tracker order: `sort_order`, then number. A ticket with no stored order sorts last. */
export function byTrackerOrder(a: RoomTicket, b: RoomTicket): number {
  const sa = a.sortOrder ?? Number.POSITIVE_INFINITY;
  const sb = b.sortOrder ?? Number.POSITIVE_INFINITY;
  if (sa !== sb) return sa < sb ? -1 : 1;
  const na = a.number ?? Number.POSITIVE_INFINITY;
  const nb = b.number ?? Number.POSITIVE_INFINITY;
  if (na !== nb) return na < nb ? -1 : 1;
  return a.id.localeCompare(b.id);
}

/** Tickets per stage, each list in tracker order. A ticket with no stage (done, past Merge)
 *  sits in no stage. Release is always empty: no ticket is fed to it (Non-goals). */
export function ticketsByStage(tickets: RoomTicket[]): Record<LiveStage, RoomTicket[]> {
  const out = Object.fromEntries(LIVE_STAGES.map((s) => [s, [] as RoomTicket[]])) as Record<
    LiveStage,
    RoomTicket[]
  >;
  for (const t of tickets) {
    if (t.stage && t.stage !== "release") out[t.stage].push(t);
  }
  for (const s of LIVE_STAGES) out[s].sort(byTrackerOrder);
  return out;
}

/** A drain's held set, flattened: one row per held ticket, or one "not reported" row. */
export interface HeldRow {
  drain: string;
  item: string | null;
  kind: string | null;
  detail: string | null;
  postedAt: string | null;
}

/** The words for one held row: "held" once, whether or not the detail already starts with it
 *  (gbfleet sends "held: ..."; older hosts too), and the kind in brackets only when it adds
 *  something. A row with no detail names its kind instead. */
export function heldLabel(kind: string | null, detail: string | null): { text: string; kind: string | null } {
  const reason = (detail ?? "").replace(/^\s*held:\s*/i, "").trim();
  if (!reason) {
    return { text: kind && kind !== "held" ? `held: ${kind}` : "held", kind: null };
  }
  return { text: `held: ${reason}`, kind: kind && kind !== "held" ? kind : null };
}

export function heldRows(board: LiveBoard): HeldRow[] {
  const out: HeldRow[] = [];
  for (const set of board.held ?? []) {
    const drain = set.drain || set.prd_id || "drain";
    if (!set.reported || set.items === null) {
      out.push({ drain, item: null, kind: null, detail: null, postedAt: set.posted_at });
      continue;
    }
    for (const it of set.items) {
      out.push({ drain, item: it.item, kind: it.kind, detail: it.detail, postedAt: set.posted_at });
    }
  }
  return out;
}

/** The room's count line. `held` is null when no drain reported a held set, and `doneToday`
 *  is null when an older server sent no count — unknown, not 0. */
export interface RoomCounts {
  inFlight: number;
  doneToday: number | null;
  bounces: number;
  held: number | null;
}

export function roomCounts(board: LiveBoard, tickets: RoomTicket[]): RoomCounts {
  const sets = (board.held ?? []).filter((s) => s.reported && s.items !== null);
  return {
    inFlight: tickets.filter((t) => t.stage !== null).length,
    doneToday: board.done_today?.count ?? null,
    bounces: tickets.reduce((n, t) => n + t.bounces, 0),
    held: sets.length ? sets.reduce((n, s) => n + (s.items?.length ?? 0), 0) : null,
  };
}

/** A block the read does not attribute: a dependency, a gate, a blocker note. The kit has
 *  two blocked states and each makes a claim; this one makes neither. */
export const PLAIN_BLOCKED = "blocked";

/** The state each ticket status reads as when nothing else (a block, an escalation) says more.
 *  A status missing here is one the page does not know, and reads as plainly blocked. */
export const STATUS_STATE: Record<string, TicketStatusState | typeof PLAIN_BLOCKED> = {
  backlog: "queued",
  next: "next",
  in_progress: "working",
  review: "in_review",
  done: "done",
  blocked: PLAIN_BLOCKED,
};

/** The state each question state gives a ticket that is not done. */
export const QUESTION_STATE: Record<string, TicketStatusState> = {
  response_needed: "blocked_needs_you",
  checking: "blocked_unstick",
};

/**
 * The status of a ticket. `question_state` is the server's one definition of who a wait is on,
 * and it is read at every status but done, blocked or not: `response_needed` needs you and
 * `checking` is being handled. A blocked ticket with no question state is plainly blocked:
 * `blocked` is true for any recorded blocker, so on its own it never tells a person to act.
 * A status or question state the page does not know is plainly blocked too: never "working",
 * never "needs you".
 */
export function ticketStatusState(t: RoomTicket): TicketStatusState | typeof PLAIN_BLOCKED {
  const byStatus = Object.hasOwn(STATUS_STATE, t.status) ? STATUS_STATE[t.status] : undefined;
  const q = t.questionState as string | null;
  if (byStatus === undefined || (q !== null && !Object.hasOwn(QUESTION_STATE, q))) return PLAIN_BLOCKED;
  if (q && t.status !== "done") return QUESTION_STATE[q]!;
  if (t.blocked || t.status === "blocked") return PLAIN_BLOCKED;
  if (t.escalated) return "escalated";
  return byStatus;
}

/** A stage's states, most urgent first. `next` and backlog tickets are all "queued": waiting. */
export const STAGE_URGENCY = [
  "needs_you",
  "unstick",
  "escalated",
  "blocked",
  "in_review",
  "working",
  "queued",
] as const;
export type StageUrgency = (typeof STAGE_URGENCY)[number];

const URGENCY_OF: Record<TicketStatusState | typeof PLAIN_BLOCKED, StageUrgency> = {
  blocked_needs_you: "needs_you",
  blocked_unstick: "unstick",
  escalated: "escalated",
  [PLAIN_BLOCKED]: "blocked",
  in_review: "in_review",
  working: "working",
  next: "queued",
  queued: "queued",
  loaded: "queued",
  done: "queued",
};

/** One ticket's place in the urgency order. */
export function ticketUrgency(t: RoomTicket): StageUrgency {
  return URGENCY_OF[ticketStatusState(t)];
}

/**
 * The most urgent state among a stage's tickets, and how many tickets are in it. `total` counts
 * tickets the read did not list (backlog, over the cap): a stage with only those is "queued".
 * Null for an empty stage.
 */
export function stageUrgency(
  tickets: RoomTicket[],
  total: number = tickets.length,
): { state: StageUrgency; count: number } | null {
  const states = tickets.map(ticketUrgency);
  const state = STAGE_URGENCY.find((u) => states.includes(u));
  if (state) return { state, count: states.filter((s) => s === state).length };
  return total > 0 ? { state: "queued", count: total } : null;
}

/** A planner dispatch: an open or claimed delegation on any board in the filter. */
export interface Dispatch {
  row: LiveDelegationRow;
  by: string;
  project: string;
}

export function dispatches(rooms: { name: string; board: LiveBoard }[]): Dispatch[] {
  const out: Dispatch[] = [];
  for (const r of rooms) {
    for (const u of r.board.users) {
      for (const a of u.agents) {
        for (const row of a.delegations?.rows ?? []) {
          if (row.state === "open" || row.state === "claimed") {
            out.push({ row, by: a.label, project: r.name });
          }
        }
      }
    }
  }
  return out;
}

function stamp(value: string | null | undefined): number {
  if (!value) return 0;
  const n = Date.parse(/(Z|[+-]\d{2}:?\d{2})$/.test(value) ? value : `${value}Z`);
  return Number.isNaN(n) ? 0 : n;
}

/** The most recent dispatch in words for the planner line; null when there is none. */
export function latestDispatch(rooms: { name: string; board: LiveBoard }[]): Dispatch | null {
  const sorted = dispatches(rooms)
    .slice()
    .sort(
      (a, b) =>
        stamp(b.row.created_at ?? b.row.claimed_at) - stamp(a.row.created_at ?? a.row.claimed_at),
    );
  return sorted[0] ?? null;
}

/** Online planners across the visible rooms, most recently seen first. A planner listed on
 *  more than one board is one planner. */
export function onlinePlanners(rooms: { board: LiveBoard }[]): LiveAgent[] {
  const seen = new Map<string, LiveAgent>();
  for (const r of rooms) {
    for (const u of r.board.users) {
      for (const a of u.agents) {
        if (a.role !== "planner" || a.state === "offline") continue;
        if (!seen.has(a.id)) seen.set(a.id, a);
      }
    }
  }
  return [...seen.values()].sort(
    (a, b) =>
      stamp(b.last_call?.at ?? b.last_seen_at) - stamp(a.last_call?.at ?? a.last_seen_at) ||
      (a.label || a.id).localeCompare(b.label || b.id),
  );
}

/** Tickets queued for work across the visible rooms: waiting tickets nobody holds, including
 *  the backlog a room only counts. */
export function plannerQueue(rooms: { board: LiveBoard; unheld?: LiveUnheld | null }[]): {
  tickets: number;
  projects: number;
} {
  let tickets = 0;
  let projects = 0;
  for (const r of rooms) {
    const waiting = roomTickets(r.board, r.unheld).filter(
      (t) => t.status === "next" || t.status === "backlog",
    ).length;
    const hidden = LIVE_STAGES.reduce(
      (n, s) => n + unheldMore(r.unheld, s) + unheldBacklog(r.unheld, s),
      0,
    );
    const n = waiting + hidden;
    if (n > 0) {
      tickets += n;
      projects += 1;
    }
  }
  return { tickets, projects };
}

/** A planner call in the project feed, with the verb that words it. */
export interface PlannerDecision {
  row: LiveFeedRow;
  verb: PlannerVerb | null;
}

/** Latest planner decisions already in the project feed: planner tools and `plannerVerb`.
 *  No second read is made for them. */
export function plannerDecisions(rows: LiveFeedRow[]): PlannerDecision[] {
  return rows
    .filter((r) => PLANNER_TOOLS.has(r.tool) || plannerVerb(r.tool) !== null)
    .map((row) => ({ row, verb: plannerVerb(row.tool) }));
}

/** One ticket's change between two polls (GRPH-3520): the old and new stage, and whether the
 *  change was a bounce or an escalation. The first read produces no change. */
export interface TicketMove {
  id: string;
  from: LiveStage | null;
  to: LiveStage | null;
  bounced: boolean;
  escalated: boolean;
  /** Pill centre in viewport pixels just before this commit, so travel starts there. */
  fromPoint?: { x: number; y: number } | null;
}

/** The words for the latest move line: names the ticket and both stages, and says bounced or
 *  escalated when that is what happened. Stays empty until a ticket actually changes. */
export function changeLine(m: TicketMove): string {
  const from = m.from ? STAGE_LABEL[m.from] : null;
  const to = m.to ? STAGE_LABEL[m.to] : null;
  const route = from && to ? ` · ${from} → ${to}` : to ? ` · ${to}` : "";
  if (m.bounced) return `${m.id} bounced${route}`;
  if (m.escalated) return `${m.id} escalated${route}`;
  return `Hand-off · ${m.id}${route}`;
}

/** True when the move goes back along the stages (e.g. Review to Build): a bounce. */
export function isBackwardMove(from: LiveStage | null, to: LiveStage | null): boolean {
  if (!from || !to) return false;
  return LIVE_STAGES.indexOf(to) < LIVE_STAGES.indexOf(from);
}

/** Group a room's tickets by PRD; tickets with no PRD fall on the maintenance line. */
export const MAINTENANCE = "Maintenance line";

export function ticketsByPrd(tickets: RoomTicket[]): { key: string; tickets: RoomTicket[] }[] {
  const groups = new Map<string, RoomTicket[]>();
  for (const t of tickets) {
    const key = t.prd ?? MAINTENANCE;
    groups.set(key, [...(groups.get(key) ?? []), t]);
  }
  return [...groups.entries()]
    .sort(([a], [b]) => (a === MAINTENANCE ? 1 : b === MAINTENANCE ? -1 : a.localeCompare(b)))
    .map(([key, ts]) => ({ key, tickets: ts }));
}

/** A room's at most five PRD lanes, ordered by most recent activity, plus the maintenance lane
 *  last (GRPH-3521). Tickets with neither a PRD nor a line stay visible on the maintenance
 *  lane. PRD titles and done/total counts come from the rooms read; absent read progress is
 *  reported as unknown, never as 0 of 0. */
export const MAX_PRD_LANES = 5;

export interface PrdLane {
  key: string;
  kind: "prd" | "maintenance";
  title: string | null;
  done: number | null;
  total: number | null;
  lastActivity: string | null;
  tickets: RoomTicket[];
}

export function prdLanes(
  tickets: RoomTicket[],
  prds: LiveRoomPrd[] | undefined,
  maintenance: LiveRoomProgress | null | undefined,
): { lanes: PrdLane[]; morePrds: number } {
  const groups = ticketsByPrd(tickets);
  const info = new Map((prds ?? []).map((p) => [p.key, p]));
  const prd: PrdLane[] = groups
    .filter((g) => g.key !== MAINTENANCE)
    .map((g): PrdLane => {
      const p = info.get(g.key);
      return {
        key: g.key,
        kind: "prd",
        title: p?.title ?? null,
        done: p?.done ?? null,
        total: p?.total ?? null,
        lastActivity: p?.last_activity_at ?? null,
        tickets: g.tickets,
      };
    })
    .sort((a, b) => {
      const aa = a.lastActivity ?? "";
      const bb = b.lastActivity ?? "";
      if (aa !== bb) return aa < bb ? 1 : -1;
      return a.key.localeCompare(b.key);
    });
  const morePrds = Math.max(0, prd.length - MAX_PRD_LANES);
  const lanes = prd.slice(0, MAX_PRD_LANES);
  const maint = groups.find((g) => g.key === MAINTENANCE);
  if (maint || (maintenance !== null && maintenance !== undefined)) {
    lanes.push({
      key: MAINTENANCE,
      kind: "maintenance",
      title: "Fixes with no PRD",
      done: maintenance?.done ?? null,
      total: maintenance?.total ?? null,
      lastActivity: maintenance?.last_activity_at ?? null,
      tickets: maint?.tickets ?? [],
    });
  }
  return { lanes, morePrds };
}

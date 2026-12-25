import { Check, Copy, Users } from "lucide-react";
import * as React from "react";
import { Link } from "react-router-dom";

import { AgentFace } from "@/components/kit/AgentFace";
import { HandOff, type HandOffParty } from "@/components/kit/HandOff";
import { TicketChip } from "@/components/kit/TicketChip";
import { Button } from "@/components/ui/button";
import { Preferences } from "@/features/harness/Preferences";
import { McpInstall } from "@/features/settings/McpInstall";
import { PlaceHeader } from "@/components/shell/PlaceHeader";
import { FETCH_FAILED, PlannerError, TableSkeleton } from "@/components/planner/PlannerStates";
import { useProjectCtx } from "@/features/ProjectContext";
import { api } from "@/lib/api";
import { copyText } from "@/lib/clipboard";
import { cn } from "@/lib/cn";
import { errorDetail } from "@/lib/errors";
import { useConfig, useFleet, useRuns } from "@/lib/queries";
import { projectPath, settingsPath } from "@/lib/routes";
import { FleetPageTabs } from "./FleetPageTabs";
import { FLEET_ADAPTERS, INSTALL_CLI, INSTALL_SUPERVISOR } from "./install";
import { WAVE_ROLES } from "./wave";
import { ReservationWaits } from "./reservationWaits";
import { WatchersPanel } from "./WatchersPanel";
import type { FleetAgent, FleetDrain, FleetDrainHost, FleetReviewSiblings } from "@/lib/types";
import { formatCount } from "@/lib/format";
import { UNDECLARED } from "@/lib/modelFamily";

/**
 * Fleet.v1 — the original roster / wave / connections page (PRD-17 D5).
 *
 * Catalog and mix live on Fleet.v2. This file stays the provision-and-watch
 * surface so the two are not one scroll.
 */

/**
 * Role colour is the STATUS that role produces, not a fourth colour vocabulary. A worker is
 * the colour of `in_progress` because that is what a worker's items become. The roster then
 * rhymes with the tracker rather than asking a reader to learn a second mapping.
 */
const ROLE_TONE: Record<string, string> = {
  planner: "text-[#b794f6] border-[#b794f6]/40",
  worker: "text-[color:var(--color-st-in_progress)] border-[color:var(--color-st-in_progress)]/40",
  // Deliberately NOT one of the two role colours. An all-in-one agent is not a worker that
  // happens to also review — it is the other posture, where the human is the reviewer and no
  // server-side gate applies. Tinting it as a role would say the opposite.
  "all-in-one": "text-muted border-line-2",
};

const ALL_IN_ONE = "all-in-one";

/**
 * Counts BY ROLE, never a bare total.
 *
 * "4 agents online" is the same number for a balanced fleet and for four workers with nobody
 * to review them — and those need opposite actions, the second being a review queue about to
 * back up. The breakdown is the whole information.
 */
function RoleCounts({ byRole, roles }: { byRole: Record<string, number>; roles: string[] }) {
  const shown = [...roles, ALL_IN_ONE].filter((r) => byRole[r]);
  if (shown.length === 0) return null;
  return (
    <span className="flex items-center gap-1.5">
      {shown.map((r) => (
        <span key={r}
          className={cn("rounded-md border px-1.5 py-0.5 font-mono text-[10px]",
                        ROLE_TONE[r] ?? "text-muted border-line-2")}>
          {byRole[r]} {r}
        </span>
      ))}
    </span>
  );
}

/**
 * The pasted prompt. `project` is the tag of the project the seat was minted into (GRPH-476).
 *
 * A seat used to leave this page carrying a role and nothing else. Twice in one afternoon
 * seats were minted into the wrong project — the request said "Fleet Walk", `activeId` said
 * `agentledger`, and neither mis-mint was detectable from the codes: diagnosing it meant
 * querying `enrolments` on the live database. A credential shown once, that cannot be shown
 * again, and does not say what it grants access to, is one you cannot audit afterwards.
 *
 * Naming it here rather than only in the panel is the difference that matters: the panel is
 * the thing the operator has already misread, and the artefact is what survives the page.
 * And it is written as a CHECK rather than a label — the agent can call `get_context` and
 * find out, which is the only step in this chain that catches a mis-mint without a human
 * noticing first.
 */
function primeSnippet(role: string, seat?: string, project?: string) {
  const scope = project
    ? `\nThis seat is for the ${project} project — call get_context first and stop if it disagrees.`
    : "";
  // The role prompt, rendered short enough to paste. `register_agent` first is the load-bearing
  // line: an agent that claims before registering is invisible to the roster and ungoverned by
  // the role gate.
  if (role === ALL_IN_ONE) {
    // The DEFAULT posture, so what this prompt teaches is what most installs actually do.
    //
    // It used to say claim_next, and that single word made the collision divvy inert on a
    // default install: `AreaReservation` has exactly one writer, inside `claim_cluster`, so
    // the reservation table stayed permanently empty and anything reading live presence
    // rendered nothing. The server had always disagreed — `_directive_next` tells every
    // non-planner role to "call claim_cluster" — and only the paste-in prompt
    // said otherwise.
    //
    // It also used to say "you are the only agent" and "move items to done yourself". Both
    // are now wrong: an all-in-one agent files into the review pool and pulls from it like
    // every other posture, which is what lets two of them review each other with no new role
    // machinery — the independence gates already refuse an agent its own work.
    return [
      "You are an all-in-one agent on a Graphban project: you plan, build, and review.",
      "Call register_agent first, then heartbeat on the interval it returns, so you appear",
      "on the roster; pass status= (one line of what you are doing) and files= (paths you",
      "are editing) so the Live page can say so. Take work with claim_cluster — it reserves the files you are about to",
      "touch, so another agent is never handed work that collides with yours.",
      "When a change is finished, move it to review rather than done. Then call claim_review",
      "to take somebody else's finished work and sign_off or bounce it with a reason.",
      "You cannot sign off what you built; if you are the only agent here, the human reviews",
      "your work unless the project owner has turned on self-review.",
    ].join("\n") + scope;
  }
  const duty =
    role === "planner" ? "Read collision_clusters and allocate. Do not claim work yourself."
    : "claim_cluster, work it, write actual touchpoints back with update_item, then move it to review. When a change is finished, call claim_review to take somebody else's work and sign_off or bounce it with a reason.";
  // The seat is substituted, so a human pastes a FILLED prompt rather than editing one —
  // that edit is the step where a code gets mangled or lands in the terminal next door.
  const call = seat
    ? `register_agent(enrolment_code="${seat}", label="<model> @ <host>")`
    : "register_agent";
  // `tools_off_limits` comes back from register_agent and is named here on purpose: the tool
  // manifest was fetched before this agent had a role, so it still lists every tool in the
  // product. Without this line the agent learns its boundary by being refused — and three
  // refusals in a row is how the server decides an agent has stopped listening.
  return `You are a ${role} in a Graphban fleet.\nCall ${call} first, then heartbeat on the interval it returns.\nIt returns tools_off_limits — the tools your role will be refused. Your tool list was fetched before you had a role, so it still shows them; do not call them.\n${duty}${scope}`;
}

/** Adapters the supervisor can actually resolve — listed in `install.ts` so Outposts
 *  cannot advertise a vendor `gbfleet up` would refuse. `codex` is absent there. */
const ADAPTERS = FLEET_ADAPTERS;

/**
 * Handing the seats to a supervisor (GRPH-556, PRD-22).
 *
 * `gbfleet` is built and tested and appeared NOWHERE in this product — while this very panel
 * mints the one artefact it consumes. `gbfleet up --seats-file` wants one enrolment code per
 * line, and the codes above are only ever rendered inside a prose prompt, so assembling that
 * file meant hand-extracting them from text that says "shown once".
 *
 * **A handoff, not a control.** The supervisor cuts worktrees and spawns processes on the
 * operator's machine; a web page cannot start one and should not pretend to. So the whole job
 * here is to hand over the exact thing to run, with the values already filled in.
 *
 * Collapsed, and only present once seats exist. Seat mode — paste a prompt into a terminal —
 * is still the normal way to run a fleet; this is the advanced path.
 */
function SupervisorHandoff({ seats, wave }: { seats: { role: string; code: string }[]; wave: string }) {
  const [open, setOpen] = React.useState(false);
  const [adapter, setAdapter] = React.useState<string>(ADAPTERS[0]);
  const origin = typeof window !== "undefined" ? window.location.origin : "";
  // Exactly the file format: one code per line and nothing else. No roles, no comments —
  // `read_seats` splits on lines, so anything decorative here is a code it would try to redeem.
  const seatsFile = seats.map((s) => s.code).join("\n");
  const command =
    `export GBFLEET_API_KEY=gb_sk_…\n` +
    `gbfleet up --server ${origin} --seats-file seats.txt \\\n` +
    `  --adapter ${adapter} --wave ${wave} -- ${adapter} --mcp-config {seat_file} -p {instruction_file}`;

  return (
    <div className="mt-3 rounded-[11px] border border-line-2 bg-surface-2/40 p-3">
      <button onClick={() => setOpen((v) => !v)}
              className="text-[11.5px] text-muted transition-colors hover:text-fg-2">
        {open ? "▾" : "▸"} Run these seats under a supervisor (advanced)
      </button>
      {open && (
        <div className="mt-3 space-y-2">
          <p className="px-1 text-small text-faint">
            <span className="font-mono">gbfleet</span> spawns one agent per seat, each in its own
            git worktree, and reaps them when the wave ends. It runs on <em>your</em> machine —
            this page can only hand you the pieces.
          </p>
          {/* HOW TO GET IT. This panel handed over a command for a binary it never said how to
              install, which makes the handoff complete only for somebody who already had it —
              and the people who need the handoff most are exactly the ones who do not. Not on
              PyPI yet, so the spec is a git URL and a subdirectory. */}
          <CopyRow label="Install the supervisor, if you have not" value={INSTALL_SUPERVISOR} />
          {/* And the client, because everything this panel produces has a terminal
              equivalent — issuing seats, reading why an agent is stuck, re-tasking one — and
              a person who is already in a shell should not have to come back here for it. */}
          <p className="px-1 text-small text-faint">
            <span className="font-mono">gban</span> is the same acts from a terminal — issue
            seats, read why an agent is stuck, re-task one. Separate package: it installs on
            laptops that never run a wave and pulls no dependencies at all, which is also why
            it is the one with a Homebrew formula —{" "}
            <span className="font-mono">brew install asc-me/tap/gban</span>. The supervisor is
            not in the tap: it exists to be resolved on <span className="font-mono">PATH</span>
            {" "}by whatever launched it.
          </p>
          <CopyRow label="Optional — the terminal client" value={INSTALL_CLI} />
          {/* THE SECOND CREDENTIAL, named because it is the first thing to get wrong. The
              supervisor authenticates with an ordinary API key; the seats are for its CHILDREN.
              Handing it a seat, or handing a child the key, both fail in confusing ways. */}
          <p className="px-1 text-small text-faint">
            The supervisor needs its own{" "}
            <Link to={settingsPath("project/api-keys")} className="text-fg-2 underline-offset-2 hover:underline">
              API key
            </Link>{" "}
            from Settings → API keys, with the <strong>Fleet admin</strong> tier — not
            a seat. Being in a fleet needs a seat; running one needs this tier. Seats are
            what it gives its children. Its own reach is deliberately narrow:{" "}
            <span className="font-mono">fleet_status</span> and{" "}
            <span className="font-mono">propose_allocation</span>, nothing that claims work.
          </p>
          <div className="flex flex-wrap items-center gap-1.5 px-1">
            <span className="text-small text-faint">Adapter:</span>
            {ADAPTERS.map((a) => (
              <button key={a} onClick={() => setAdapter(a)} aria-pressed={adapter === a}
                      className={cn("rounded-md border px-2 py-0.5 font-mono text-[10.5px] transition-colors",
                                    adapter === a ? "border-accent/50 bg-surface-3 text-fg"
                                                  : "border-control text-muted hover:text-fg-2")}>
                {a}
              </button>
            ))}
          </div>
          <CopyRow label={`seats.txt — ${seats.length} code${seats.length === 1 ? "" : "s"}, one per line`}
                   value={seatsFile} />
          <CopyRow label="Then run" value={command} />
          <p className="px-1 text-small text-faint">
            Which adapter and which model are not the same question, and the model decides
            whether this works at all — see{" "}
            <span className="font-mono">docs/fleet-adapters.md</span>.
          </p>
        </div>
      )}
    </div>
  );
}


function CopyRow({ label, value }: { label: string; value: string }) {
  const [done, setDone] = React.useState(false);
  return (
    <div className="rounded-[11px] border border-line-2 bg-surface-2 p-3">
      <div className="mb-1.5 flex items-center justify-between">
        <span className="text-[12px] text-fg-2">{label}</span>
        <Button
          size="sm"
          onClick={async () => { await copyText(value); setDone(true); setTimeout(() => setDone(false), 1200); }}
        >
          {done ? <Check size={13} /> : <Copy size={13} />}
        </Button>
      </div>
      <pre className="overflow-x-auto whitespace-pre-wrap break-all font-mono text-small text-muted">
        {value}
      </pre>
    </div>
  );
}

/**
 * How long since an agent last reported.
 *
 * Null is "never reported", which is a registered agent that has not run — different from
 * one that ran and stopped, and the two would otherwise both render as silence.
 */
function heartbeatLabel(at: string | null): string {
  if (!at) return "no heartbeat yet";
  const iso = /(Z|[+-]\d{2}:?\d{2})$/.test(at) ? at : `${at}Z`;
  const s = Math.max(0, Math.floor((Date.now() - new Date(iso).getTime()) / 1000));
  if (s < 60) return `${s}s ago`;
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  return `${Math.floor(s / 86400)}d ago`;
}

/**
 * Roster order (GRPH-2157): present agents first, then offline ones by most recently seen.
 * Offline agents never lead the list that answers "who is here now". A missing
 * `last_seen_at` sorts last among the offline; ties keep server order.
 */
export function rosterOrder(agents: FleetAgent[]): FleetAgent[] {
  const seen = (a: FleetAgent) => (a.last_seen_at ? Date.parse(a.last_seen_at) || 0 : 0);
  return agents
    .map((a, i) => ({ a, i }))
    .sort((x, y) => {
      const xo = x.a.state === "offline" ? 1 : 0;
      const yo = y.a.state === "offline" ? 1 : 0;
      if (xo !== yo) return xo - yo;
      if (xo === 1) {
        const d = seen(y.a) - seen(x.a);
        if (d !== 0) return d;
      }
      return x.i - y.i;
    })
    .map(({ a }) => a);
}

/**
 * An agent's declared vendor and model, from the capabilities it registered with (GRPH-2942).
 * Anything it did not declare reads `undeclared`, the word the Live roster uses.
 */
export function agentIdentity(caps: Record<string, unknown> | null | undefined): { vendor: string; model: string } {
  const word = (v: unknown) => (typeof v === "string" && v.trim() ? v.trim() : UNDECLARED);
  return { vendor: word(caps?.vendor), model: word(caps?.model) };
}

/** A Hand-off party for an agent id, drawn from the roster; an agent the roster does not carry
 *  is still named, with an undeclared face. */
export function handOffParty(
  id: string | null | undefined, label: string | null | undefined, roster: FleetAgent[],
): HandOffParty {
  // No recorded builder is still a party: undeclared, and unnamed unless a label says who.
  const a = id ? roster.find((x) => x.id === id || x.key === id) : undefined;
  const name = label || a?.key || id || undefined;
  return { ...agentIdentity(a?.capabilities), ...(name ? { name } : {}) };
}

function AgentRow({ a, onDismiss, onRetask, roles = [], dismissed }: {
  a: FleetAgent; onDismiss?: (id: string, undo?: boolean) => void;
  onRetask?: (id: string, role: string) => void; roles?: string[]; dismissed?: boolean;
}) {
  const offline = a.state === "offline";
  const quarantined = a.state === "quarantined";
  // An EMPTY ceiling is "no key to ask", which is the unrestricted case, not the empty one.
  const ceiling = a.credential_roles ?? [];
  const reachable = ceiling.length ? roles.filter((r) => ceiling.includes(r)) : roles;
  return (
    <div
      data-testid="agent-row"
      className={cn(
        "flex items-center gap-3 rounded-[11px] border border-line-2 bg-surface-2 px-3 py-2.5",
        // An offline row only appears behind "Show offline" (GRPH-2213), and is faded there
        // so it cannot be mistaken for a live one.
        offline && "opacity-55",
        quarantined && "border-[color:var(--color-st-blocked)]/50",
      )}
    >
      <AgentFace size={24} {...agentIdentity(a.capabilities)} name={a.key} />
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-2">
          <span className="font-mono text-small text-faint">{a.key}</span>
          <span className="truncate text-[13px] text-fg-2">{a.label || "unnamed agent"}</span>
        </div>
        <div className="mt-0.5 font-mono text-[10.5px] text-faint">
          {/* WHICH credential this agent authenticated with. A stale key in a client config is
              otherwise invisible here: the agent, its role and its state all look right, and
              the fact that explains a surprising role is the one thing not shown. `single`
              marks a credential a role hint cannot narrow — so an all-in-one key that still
              produces a worker is legible as the OLD key rather than a broken gate. */}
          {a.credential && (
            <span className="mr-2 text-muted-2">
              {a.credential}
              {a.credential_posture === "single" && (
                <span className="ml-1 text-faint">· single</span>
              )}
            </span>
          )}
          {/* O3: a forgotten code makes an agent silently all-in-one — safe, but not a
              fleet. The server can only report the fact; making it impossible to miss is
              this row's job. */}
          {!a.enrolment_id && (
            <span className="mr-2 text-[color:var(--color-st-blocked)]">not enrolled</span>
          )}
          {a.worktree || "no worktree"}
          {a.branch ? ` · ${a.branch}` : ""}
          {/* The fleet released the ITEM by itself. The BRANCH is state only a human can
              resolve, so it is surfaced in the row rather than left in a log. */}
          {a.branch_orphaned && (
            <span className="ml-2 text-[color:var(--color-st-blocked)]">branch orphaned</span>
          )}
        </div>
        {/* WHAT it was last told no for. The count alone said "idle worker" for an agent
            being refused on every planner-only call it made, and diagnosing one took a
            database query (GRPH-774). Cleared by its next successful call, so this is a live
            problem rather than history. */}
        {a.last_refusal && (
          <div data-testid="agent-refusal"
               className="mt-0.5 text-small text-[color:var(--color-st-blocked)]">
            refused {a.last_refusal.tool}
            {a.last_refusal.count > 1 ? ` ×${a.last_refusal.count}` : ""} — {a.last_refusal.reason}
          </div>
        )}
      </div>
      <div className="flex flex-col items-end gap-1">
        {onRetask && a.credential_posture !== "single" && reachable.length > 1 ? (
          /* The human above the fleet can re-task an agent (GRPH-774). Agents could re-task
             each other through `assign_role` and the person who owns the credential could
             not, so a project whose only live agent was a worker had no way forward. The
             CREDENTIAL CEILING still decides what is reachable — the server refuses a role
             the key does not permit, and an all-in-one posture has no selector at all
             because narrowing it is not a role change. */
          <select
            aria-label={`Role for ${a.id}`}
            data-testid="agent-role"
            className={cn("rounded-md border bg-transparent px-1.5 py-0.5 font-mono",
                          "text-[10px] uppercase",
                          ROLE_TONE[a.active_role] ?? "text-muted border-control")}
            value={a.active_role}
            onChange={(e) => onRetask(a.id, e.target.value)}
          >
            {/* Its CURRENT role first, even if the server no longer offers it: a selector
                that omitted it would render as though the agent held a different one. */}
            {!roles.includes(a.active_role) && (
              <option value={a.active_role}>{a.active_role}</option>
            )}
            {/* From the SERVER's list, never a literal. `fleet_status` carries `roles`
                because the role set is the server's to define — PRD-39 reduced it to two and
                a hard-coded third here would offer a role every save then refuses.
                Then narrowed to THIS AGENT'S CEILING (GRPH-780): a fleet key permits the
                roles it was minted for, and offering the others meant discovering per click
                which ones 409. A key with no ceiling recorded permits all of them. */}
            {reachable.map((r) => (
              <option key={r} value={r}>{r}</option>
            ))}
          </select>
        ) : (
          <span className={cn("rounded-md border px-2 py-0.5 font-mono text-[10px] uppercase",
                              ROLE_TONE[a.active_role] ?? "text-muted border-line-2")}>
            {a.active_role}
          </span>
        )}
        <span className="font-mono text-[10px] text-faint">{a.state}</span>
        {/* WHEN it was last heard from, not just that it is offline. `offline` alone cannot
            tell a process that died thirty seconds ago from one gone for a week, and those
            call for opposite responses: wait, or go clean up the branch it left behind. */}
        <span className="font-mono text-meta text-faint-2" title={a.last_seen_at ?? undefined}>
          {heartbeatLabel(a.last_seen_at)}
        </span>
      </div>
      <div className="w-48 text-right text-small text-muted">
        {a.holdings.length === 0
          ? <span className="text-faint">holding nothing</span>
          : a.holdings.map((h) => (
              <div key={h.id} className="flex items-center justify-end gap-1.5 truncate">
                {/* GRPH-2942: each held ticket is a kit Ticket Chip — the holder's face and the
                    ticket id. Rework stays in the phase text: the roster carries "bounced",
                    not a count, so the chip's bounce count is left out rather than guessed. */}
                <TicketChip face={{ ...agentIdentity(a.capabilities), name: a.key }} id={h.id} />
                {/* The phase is an INFERENCE, so the title carries the signal that produced
                    it — a derived label nobody can check is one they have to trust. `stale`
                    is dimmed rather than coloured: it means the agent is gone and these
                    signals are frozen, which must not read like work in flight. */}
                <span className={h.phase === "stale" || h.phase === "unknown"
                                   ? "text-faint italic" : "text-faint-2"}
                      title={h.phase_basis}>
                  {h.phase}{h.bounced ? " · rework" : ""}
                </span>
              </div>
            ))}
      </div>
      {onDismiss && (
        <button onClick={() => onDismiss(a.id, dismissed)}
                className="text-small text-faint hover:text-fg-2">
          {dismissed ? "Restore" : "Dismiss"}
        </button>
      )}
    </div>
  );
}

export function FleetView() {
  // `active` as well as `activeId` (GRPH-476): eight write calls on this page are scoped to
  // the active project and none of them said which one. The id is what the API needs; the
  // NAME is what an operator can check against what they meant.
  const { activeId, active } = useProjectCtx();
  const scope = active?.tag || active?.name || activeId;
  const { data: config } = useConfig();
  const fleetQ = useFleet(activeId);
  const { data, refetch } = fleetQ;
  // PRD-47 S1: "No agents yet" is a claim about the roster. A failed read used to
  // reach it, so an unreachable server said the fleet was empty.
  const fleetFailed = fleetQ.isError && !data;
  // Same defect from the other side: before the first response there is no roster to call
  // empty, so the roster and the tab badge say "loading", never "no agents".
  const fleetLoading = !data && !fleetQ.isError;
  const viewHref = (view: string) =>
    config?.hosted_mode && active?.tag ? projectPath(active.tag, view) : `/${view}`;
  const [role, setRole] = React.useState("worker");
  const [minted, setMinted] = React.useState<{ plaintext: string; role: string } | null>(null);
  // Held in component state ONLY, and never written anywhere: these are plaintext credentials,
  // shown once, exactly like the single-role mint above.
  const [minting, setMinting] = React.useState(false);
  // Seats are plaintext, shown once, and held in component state ONLY — never persisted.
  const [seatPlan, setSeatPlan] = React.useState<Record<string, number>>({});
  const [issued, setIssued] = React.useState<{ id: string; role: string; code: string }[]>([]);
  const [error, setError] = React.useState("");
  const [confirming, setConfirming] = React.useState<null | {
    keys: number; seats: number; agents: number; leases: number; reservations: number;
  }>(null);
  const [confirmWave, setConfirmWave] = React.useState<string | null>(null);
  // The counts must never lag the selection. A confirm showing wave-1's damage while wave-2
  // is chosen is the precise failure this dialog exists to prevent, so the numbers are hidden
  // while a new preview is in flight rather than left showing the previous wave's.
  const [previewing, setPreviewing] = React.useState(false);
  // One flag per tab. A single shared one meant expanding spent SEATS also expanded revoked
  // CREDENTIALS on the other tab — two unrelated disclosures moving together, which is
  // confusing precisely because the tabs exist to keep those questions apart.
  const [showSpentSeats, setShowSpentSeats] = React.useState(false);
  const [showDeadCreds, setShowDeadCreds] = React.useState(false);
  // GRPH-2213: fleets are ephemeral, so the roster opens on who is here NOW. Every offline
  // agent sits behind one toggle, off on every page load.
  const [showOffline, setShowOffline] = React.useState(false);
  // GRPH-1229: pages of the offline agents the server folded into a count, fetched on demand.
  const [collapsedRows, setCollapsedRows] = React.useState<FleetAgent[]>([]);
  const [collapsedTotal, setCollapsedTotal] = React.useState<number | null>(null);
  const [collapsedBusy, setCollapsedBusy] = React.useState(false);
  // The pages belong to one project. Switching project drops them, and a page that lands
  // after the switch is discarded rather than appended to the next project's list.
  const collapsedFor = React.useRef(activeId);
  // GRPH-1237: offline agents whose only claim to attention is an orphaned branch are paged
  // separately — thousands after a busy wave history — with the same on-demand paging.
  const [orphanRows, setOrphanRows] = React.useState<FleetAgent[]>([]);
  const [orphanTotal, setOrphanTotal] = React.useState<number | null>(null);
  const [orphanBusy, setOrphanBusy] = React.useState(false);
  React.useEffect(() => {
    collapsedFor.current = activeId;
    setCollapsedRows([]);
    setCollapsedTotal(null);
    setOrphanRows([]);
    setOrphanTotal(null);
  }, [activeId]);
  const [showDismissed, setShowDismissed] = React.useState(false);
  // The role-narrowed mint is the older path. Collapsed so the empty roster cannot
  // still teach "mint a credential below" after seats became the recommended onboard.
  const [showWaveKey, setShowWaveKey] = React.useState(false);
  // The wave label comes BACK from the server now. It used to be hardcoded `wave-1` here, so
  // every wave for weeks landed in one bucket and End wave always ended everything.
  const [wave, setWave] = React.useState<string | null>(null);
  // TWO tabs, one question each: "who can reach this project and who is here now", and "what
  // is running right now". The previous three were organised by OBJECT — agents, seats,
  // credentials — while the work is organised by CADENCE: a credential is written once per
  // machine, seats are issued per wave, the roster is watched continuously. A Credentials tab
  // that only listed things was a tab you visit once and never again.
  const [tab, setTab] = React.useState<"connections" | "wave" | "work">("connections");

  async function mint() {
    setError("");
    try {
      const out = await api.mintFleetKey({ project_id: activeId, role, wave: wave ?? "wave-1" });
      setMinted({ plaintext: out.plaintext, role: out.role });
    } catch (e) {
      setError(errorDetail(e, "could not mint a wave key"));
    }
  }

  async function issueSeats() {
    setError("");
    setMinting(true);
    try {
      const roles: string[] = WAVE_ROLES.flatMap((r) => Array(seatPlan[r] ?? 0).fill(r));
      const out = await api.issueSeats({ project_id: activeId, roles });
      setWave(out.wave);
      setIssued(out.seats);
      setSeatPlan({});
      await refetch();
    } catch (e) {
      setError(errorDetail(e, "could not issue the seats"));
    } finally {
      setMinting(false);
    }
  }

  async function retask(agentId: string, role: string) {
    setError("");
    try {
      await api.setAgentRole(agentId, role, "re-tasked from the Fleet view");
      await refetch();
    } catch (e) {
      // The ceiling refusing is the ordinary case, not a fault: a credential minted for one
      // role cannot be talked past, and the server's message names what would have to change.
      setError(errorDetail(e, "could not change that agent's role"));
    }
  }

  async function reissue(seatId: string) {
    setError("");
    try {
      const out = await api.reissueSeat(seatId);
      // Appended rather than replacing: the operator may be part-way through pasting the
      // others, and dropping those would cost codes that cannot be shown again.
      setIssued((prev) => [...prev, { id: out.id, role: out.role, code: out.code }]);
      await refetch();
    } catch (e) {
      setError(errorDetail(e, "could not reissue that seat"));
    }
  }

  async function clearUnusedSeats() {
    setError("");
    try {
      // Unused only. A consumed seat records which agent took what, and ending the wave is
      // what stops a live session — clearing leftovers must not do either by accident.
      await api.revokeUnusedSeats(activeId);
      setIssued([]);
      await refetch();
    } catch (e) {
      setError(errorDetail(e, "could not clear the unused seats"));
    }
  }

  async function dismiss(id: string, undo = false) {
    setError("");
    try {
      await api.dismissAgent(id, undo);
      // The server never collapses a dismissed agent (GRPH-1229), so dismissing a collapsed
      // row takes it out of the server's list too: splice it and the total, and the next
      // page's offset still lines up. A restore can land anywhere in that list, so the pages
      // are dropped and fetched again rather than guessed at.
      if (undo) {
        setCollapsedRows([]);
        setCollapsedTotal(null);
        setOrphanRows([]);
        setOrphanTotal(null);
      } else if (orphanRows.some((a) => a.id === id)) {
        setOrphanRows((rows) => rows.filter((a) => a.id !== id));
        setOrphanTotal((t) => (t === null ? t : t - 1));
      } else if (collapsedRows.some((a) => a.id === id)) {
        setCollapsedRows((rows) => rows.filter((a) => a.id !== id));
        setCollapsedTotal((t) => (t === null ? t : t - 1));
      }
      await refetch();
    } catch (e) {
      // The server refuses an agent that still holds work — surfaced verbatim, because the
      // reason IS the instruction: release it first.
      setError(errorDetail(e, "could not dismiss that agent"));
    }
  }

  async function clearExpiredCredentials() {
    setError("");
    try {
      // EXPIRED only. "Unused" is the tempting second signal and is a trap: a key minted five
      // minutes ago for a machine nobody has set up yet has never been used, and sweeping on
      // that would revoke an operator's own setup before they finished it.
      await api.revokeExpiredKeys(activeId);
      await refetch();
    } catch (e) {
      setError(errorDetail(e, "could not clear the expired keys"));
    }
  }

  async function revokeCredential(id: string) {
    setError("");
    try {
      await api.revokeKey(id);
      await refetch();
    } catch (e) {
      setError(errorDetail(e, "could not revoke that key"));
    }
  }

  async function previewWave(w: string) {
    setError("");
    setConfirmWave(w);
    setPreviewing(true);
    try {
      setConfirming(await api.endWavePreview(activeId, w));
    } catch (e) {
      setConfirming(null);
      setError(errorDetail(e, "could not read that wave"));
    } finally {
      setPreviewing(false);
    }
  }

  async function askEndWave() {
    await previewWave(liveWave);
  }

  async function doEndWave() {
    try {
      await api.endWave(activeId, confirmWave ?? liveWave);
      setConfirming(null);
      setConfirmWave(null);
      setMinted(null);
      setIssued([]);
      await refetch();
    } catch (e) {
      setError(errorDetail(e, "could not end the wave"));
    }
  }

  const agents = data?.agents ?? [];
  // WHICH wave End wave ends. Before, this was the hardcoded `wave-1`; leaving it blank once
  // waves started incrementing would have meant "every wave in the project", which is a
  // bigger hammer than the button promises. Falls back to the newest wave the seats know
  // about, so the confirm always names a real cohort.
  // Every wave this project has, newest first. Drawn from BOTH tables because a wave owns
  // seats now and owned keys before PRD-19 — a wave whose keys are still around is still a
  // wave somebody may want to end.
  // Server-computed: a wave is offered only while it owns an un-revoked seat or key. Derived
  // client-side this listed every wave that had EVER existed — three dead cohorts without one
  // live seat between them.
  const waves = data?.waves ?? [];

  // A seat is LIVE if it can still do something: unused (redeemable) or consumed by an agent
  // that may still be working. Revoked and expired are history.
  const liveSeats = (data?.seats ?? []).filter((s) => s.state === "unused" || s.state === "consumed");
  const spentSeats = (data?.seats ?? []).filter((s) => s.state === "revoked" || s.state === "expired");
  const liveCreds = (data?.credentials ?? []).filter((c) => !c.revoked);
  const deadCreds = (data?.credentials ?? []).filter((c) => c.revoked);

  // GRPH-2213: the default roster is the agents that are not offline. Fleets are ephemeral,
  // so offline history does not belong in the view that answers "who is here now". Every
  // offline agent is behind "Show offline", the ones still holding work or an orphaned branch
  // first. Those are unfinished business — a lease nobody can finish, or a branch only a
  // human can resolve — so a notice above the roster names them rather than letting the
  // toggle hide them silently.
  // Dismissed rows are out of every group — a human said they were done with them, and the
  // row survives only because durable work references the id.
  const kept = agents.filter((a) => !a.dismissed);
  const dismissed = agents.filter((a) => a.dismissed);
  const shownAgents = kept.filter((a) => a.state !== "offline");
  const holdingOffline = rosterOrder(kept.filter(
    (a) => a.state === "offline" && (a.holdings.length > 0 || a.branch_orphaned)));
  const goneAgents = rosterOrder(kept.filter(
    (a) => a.state === "offline" && a.holdings.length === 0 && !a.branch_orphaned));
  // Un-enrolled agents hold no seat: the single-agent posture, which is legitimate and simply
  // is not a fleet. Grouped BELOW rather than hidden — these are live processes doing work,
  // not history, so the disclosure is about order rather than concealment.
  const fleetAgents = rosterOrder(shownAgents.filter((a) => a.enrolled));
  const soloAgents = rosterOrder(shownAgents.filter((a) => !a.enrolled));
  // Already dead, so revoking only tidies the list. Deliberately NOT "never used" — see
  // clearExpiredCredentials.
  const expiredCreds = liveCreds.filter(
    (c) => c.expires_at !== null && new Date(c.expires_at) <= new Date());

  const orphanedCount = data?.collapsed?.by_kind?.orphaned ?? 0;
  const collapsedCount = (data?.collapsed?.by_kind?.quiet ?? (data?.collapsed?.count ?? 0) - orphanedCount);
  const offlineCount = holdingOffline.length + goneAgents.length + orphanedCount + collapsedCount;
  // GRPH-2226: "still hold work" counts only offline agents with a lease (a claim or a review
  // claim). An orphaned agent — offline, a branch on record, NO lease (the server's `orphaned`
  // excludes held agents) — holds nothing, so counting it told a person thousands of leases
  // were stuck when none were. Orphaned branches get their own, separately worded line.
  const offlineHoldingCount = holdingOffline.filter((a) => a.holdings.length > 0).length;
  const offlineOrphanedCount =
    holdingOffline.filter((a) => a.holdings.length === 0).length + orphanedCount;
  function openOffline() {
    if (orphanedCount > 0 && orphanRows.length === 0) void loadOrphaned();
    if (collapsedCount > 0 && collapsedRows.length === 0) void loadCollapsed();
    setShowOffline(true);
  }
  async function loadOrphaned() {
    const project = activeId;
    setOrphanBusy(true);
    try {
      const page = await api.fleetCollapsed(project ?? "", orphanRows.length, 100, "orphaned");
      if (collapsedFor.current !== project) return;
      setOrphanRows((rows) => [...rows, ...page.agents]);
      setOrphanTotal(page.total);
    } catch (e) {
      setError(errorDetail(e, "could not load offline agents"));
    } finally {
      setOrphanBusy(false);
    }
  }
  async function loadCollapsed() {
    const project = activeId;
    setCollapsedBusy(true);
    try {
      const page = await api.fleetCollapsed(project ?? "", collapsedRows.length, 100, "quiet");
      if (collapsedFor.current !== project) return;
      setCollapsedRows((rows) => [...rows, ...page.agents]);
      setCollapsedTotal(page.total);
    } catch (e) {
      setError(errorDetail(e, "could not load offline agents"));
    } finally {
      setCollapsedBusy(false);
    }
  }

  const reviewCount = (data?.review_queue ?? []).length;

  const liveWave = wave ?? waves[0] ?? "wave-1";

  // GRPH-2218: "seen this week" replaces the lifetime total. Counted from the roster the
  // server sent (live agents plus the recently seen), never from `data.total`.
  const weekAgo = Date.now() - 7 * 24 * 3600 * 1000;
  const seenThisWeek = agents.filter(
    (a) => !a.dismissed && (a.state !== "offline" || (a.last_seen_at ? Date.parse(a.last_seen_at) >= weekAgo : false)),
  ).length;
  // Running drains only, each linked to its report on the Runs page.
  const runsQ = useRuns(activeId, { outcome: "running" });
  const runningRuns = (runsQ.data?.runs ?? []).filter((r) => r.outcome === "running");

  return (
    <div className="flex h-full min-h-0 flex-col" data-testid="fleet-v1">
      <PlaceHeader
        viewName="Fleet"
        purpose={data
          ? `${formatCount(data.online)} online now · ${formatCount(seenThisWeek)} seen this week · heartbeat every ${data.heartbeat_interval_seconds}s`
          : "Agents working this project, and what they hold."}
        action={
          <div className="flex items-center gap-3">
            <Link
              to={viewHref("harness")}
              className="text-[12px] text-muted transition-colors hover:text-fg-2"
            >
              Harness performance
            </Link>
            <Link
              to={viewHref("outposts")}
              className="text-[12px] text-muted transition-colors hover:text-fg-2"
            >
              Outposts
            </Link>
          </div>
        }
      />
      <FleetPageTabs active="manage" />
      {data && data.online > 0 && (
        <div className="flex-none border-b border-line px-5 py-2">
          <div className="flex items-center gap-2">
            <RoleCounts byRole={data.by_role ?? {}} roles={data.roles ?? []} />
            <span className="text-small text-faint">
              {data.posture === "fleet"
                ? "specialised roles — the fleet reviews itself"
                : "single-agent — you are the reviewer"}
            </span>
            <span className="text-small text-faint">
              · deterministic
            </span>
          </div>
        </div>
      )}

      <div className="min-h-0 flex-1 overflow-y-auto p-6">
       <div data-testid="fleet-content">
        {error && <p className="mb-3 text-[12px] text-red-400">{error}</p>}

        {activeId && <WatchersPanel projectId={activeId} />}

        {confirming && (
          <div className="mb-5 rounded-[11px] border border-[color:var(--color-st-blocked)]/50 bg-surface-2 p-4">
            {/* WHICH wave, chosen explicitly. Ending a wave is irreversible, and before this
                the target was whatever the page happened to think was current — fine with one
                wave, wrong the moment there are two. */}
            {waves.length > 1 && (
              <div className="mb-2 flex flex-wrap items-center gap-1.5">
                <span className="text-small text-faint">Wave:</span>
                {waves.map((w) => (
                  <button
                    key={w}
                    onClick={() => previewWave(w)}
                    aria-pressed={(confirmWave ?? liveWave) === w}
                    className={cn("rounded-md border px-2 py-0.5 font-mono text-[10.5px] transition-colors",
                                  (confirmWave ?? liveWave) === w
                                    ? "border-accent/50 bg-surface-3 text-fg"
                                    : "border-control text-muted hover:text-fg-2")}
                  >
                    {w}
                  </button>
                ))}
              </div>
            )}
            <p className="text-[13px] text-fg-2">
              {previewing ? (
                // Never show the previous wave's numbers against a new selection.
                <span className="text-muted">Reading {confirmWave}…</span>
              ) : (
                <>
                  End <span className="font-mono">{confirmWave ?? liveWave}</span> in{" "}
                  <span className="font-mono">{scope}</span>: revoke{" "}
                  {confirming.seats} seat{confirming.seats === 1 ? "" : "s"}
                  {/* Keys are named ONLY when the wave owns some. Under enrolment a wave owns
                      seats and no keys, so a permanent "revoke 0 keys" clause was describing
                      a mechanism that no longer applies to new waves — and burying the number
                      that does matter. Old waves predating PRD-19 still own keys, and for
                      those it is real damage that must be named. */}
                  {confirming.keys > 0 && (
                    <> and {confirming.keys} wave-tagged key{confirming.keys === 1 ? "" : "s"}</>
                  )}
                  , release {confirming.leases} lease{confirming.leases === 1 ? "" : "s"} and{" "}
                  {confirming.reservations} reservation{confirming.reservations === 1 ? "" : "s"}?
                </>
              )}
            </p>
            <p className="mt-1 text-[12px] text-muted">
              Your own API key is untouched — only wave-tagged keys and this wave&apos;s
              seats, in <span className="font-mono">{scope}</span> only. This cannot be undone.
            </p>
            <div className="mt-3 flex gap-2">
              <Button onClick={doEndWave} disabled={previewing}>
                End {confirmWave ?? liveWave}
              </Button>
              <Button onClick={() => setConfirming(null)}>Cancel</Button>
            </div>
          </div>
        )}

        {/* Three views of one fleet, because they answer different questions and the walk
            kept crossing between them: WHO is out there, WHAT seats are outstanding, and
            WHICH credential each agent is on. Previously the last of those lived on another
            screen entirely. */}
        <div className="mb-3 flex gap-1">
          {([
            ["connections", `Connections${fleetLoading ? " (…)" : agents.length ? ` (${agents.length})` : ""}`],
            ["wave", `Wave${(data?.seats ?? []).filter((s) => s.state === "unused").length
              ? ` (${data!.seats.filter((s) => s.state === "unused").length} unused)` : ""}`],
            // The count rides the LABEL so the queue stays legible from any tab. Burying
            // "3 items waiting, all built by the only reviewer" behind a click is the one
            // real cost of tabbing this page, and this is what pays it.
            ["work", `Work${reviewCount ? ` (${reviewCount} in review)` : ""}`],
          ] as const).map(([id, label]) => (
            <button
              key={id}
              onClick={() => setTab(id)}
              aria-pressed={tab === id}
              className={cn("rounded-[9px] border px-3 py-1.5 text-[12px] transition-colors",
                            tab === id ? "border-accent/50 bg-surface-3 text-fg"
                                       : "border-control text-muted hover:text-fg-2")}
            >
              {label}
            </button>
          ))}
          <span className="self-center pl-2 font-mono text-small text-faint">{liveWave}</span>
        </div>

        {/* A number in a tab label is easy to miss when you are looking at something else.
            Work waiting for a second pair of eyes is the one thing on this page that stalls a
            fleet, so the other tabs say so in a sentence and take you there. Shown ONLY when
            there is something waiting — a permanent banner is one you stop reading. */}
        {tab !== "work" && reviewCount > 0 && (
          <button
            onClick={() => setTab("work")}
            className="mb-4 flex w-full items-center gap-2 rounded-[11px] border border-[color:var(--color-st-review)]/40 bg-surface-2 px-3 py-2 text-left text-[12px] text-fg-2 hover:border-[color:var(--color-st-review)]/70"
          >
            <span className="font-mono text-small text-[color:var(--color-st-review)]">
              {reviewCount}
            </span>
            item{reviewCount === 1 ? "" : "s"} waiting for review
            <span className="ml-auto text-small text-muted">Work →</span>
          </button>
        )}

        {tab === "connections" && (
          <>
        <Section title="Roster" desc="Agents here now. Fleets are ephemeral — offline agents are behind Show offline.">
          {fleetFailed ? (
            <PlannerError message={FETCH_FAILED} onRetry={() => void refetch()} />
          ) : fleetLoading ? (
            <TableSkeleton rows={3} columns={3} />
          ) : agents.length === 0 && collapsedCount === 0 && orphanedCount === 0 ? (
            <Empty>
              No agents yet. One agent needs an API key in Settings and no seat.
              A fleet issues seats on Wave — a seat is the role, not a second key.
              <span className="mt-2 flex justify-center gap-4">
                <Link
                  to={settingsPath("project/api-keys")}
                  className="text-[12px] text-muted hover:text-fg-2"
                >
                  Mint an API key →
                </Link>
                <button
                  type="button"
                  onClick={() => setTab("wave")}
                  className="text-[12px] text-muted hover:text-fg-2"
                >
                  Issue seats on Wave →
                </button>
              </span>
            </Empty>
          ) : (
            <div className="space-y-2">
              {offlineHoldingCount > 0 && !showOffline && (
                // A lease nobody can finish must not hide behind the toggle: say so, and one
                // click opens it.
                <button type="button" onClick={openOffline} data-testid="offline-holding-notice"
                        className="w-full text-left text-small text-[color:var(--color-st-blocked)] hover:underline">
                  {offlineHoldingCount} offline agent{offlineHoldingCount === 1 ? "" : "s"} still hold{offlineHoldingCount === 1 ? "s" : ""} work
                </button>
              )}
              {offlineOrphanedCount > 0 && !showOffline && (
                // A branch with no lease is not stuck work — only a branch a human may want to
                // resolve — so it is named as such, and not in the warning colour.
                <button type="button" onClick={openOffline} data-testid="offline-orphaned-notice"
                        className="w-full text-left text-small text-faint hover:text-fg-2 hover:underline">
                  {offlineOrphanedCount} offline agent{offlineOrphanedCount === 1 ? "" : "s"} left an orphaned branch
                </button>
              )}
              {shownAgents.length === 0 && (
                <div className="text-small text-muted">No agents online.</div>
              )}
              {fleetAgents.map((a) => <AgentRow key={a.id} a={a} onDismiss={dismiss} onRetask={retask}
                                        roles={data?.roles ?? []} />)}
              {soloAgents.length > 0 && (
                <>
                  <div className="pt-1 text-small text-faint">
                    {soloAgents.length} un-enrolled · single-agent — API key, no seat
                  </div>
                  {soloAgents.map((a) => <AgentRow key={a.id} a={a} onDismiss={dismiss} onRetask={retask}
                                        roles={data?.roles ?? []} />)}
                </>
              )}
              {offlineCount > 0 && (
                <button onClick={() => (showOffline ? setShowOffline(false) : openOffline())}
                        aria-expanded={showOffline}
                        className="w-full pt-1 text-left text-small text-faint hover:text-fg-2">
                  {showOffline ? "Hide" : "Show"} offline ({offlineCount})
                </button>
              )}
              {showOffline && holdingOffline.map((a) => <AgentRow key={a.id} a={a} onDismiss={dismiss} onRetask={retask}
                                        roles={data?.roles ?? []} />)}
              {showOffline && orphanRows.map((a) => <AgentRow key={a.id} a={a} onDismiss={dismiss} onRetask={retask}
                                        roles={data?.roles ?? []} />)}
              {showOffline && orphanRows.length < (orphanTotal ?? orphanedCount) && (
                <button onClick={() => void loadOrphaned()} disabled={orphanBusy}
                        className="w-full text-left text-small text-faint hover:text-fg-2">
                  {orphanBusy ? "Loading…" : `Load more orphaned (${orphanRows.length} of ${orphanTotal ?? orphanedCount})`}
                </button>
              )}
              {showOffline && goneAgents.map((a) => <AgentRow key={a.id} a={a} onDismiss={dismiss} onRetask={retask}
                                        roles={data?.roles ?? []} />)}
              {showOffline && collapsedRows.map((a) => <AgentRow key={a.id} a={a} onDismiss={dismiss} onRetask={retask}
                                        roles={data?.roles ?? []} />)}
              {showOffline && collapsedRows.length < (collapsedTotal ?? collapsedCount) && (
                <button onClick={() => void loadCollapsed()} disabled={collapsedBusy}
                        className="w-full text-left text-small text-faint hover:text-fg-2">
                  {collapsedBusy ? "Loading…" : `Load more (${collapsedRows.length} of ${collapsedTotal ?? collapsedCount})`}
                </button>
              )}
              {dismissed.length > 0 && (
                <button onClick={() => setShowDismissed((v) => !v)}
                        className="w-full text-left text-small text-faint hover:text-fg-2">
                  {showDismissed ? "Hide" : "Show"} {dismissed.length} dismissed
                </button>
              )}
              {showDismissed && dismissed.map((a) => (
                <AgentRow key={a.id} a={a} onDismiss={dismiss} dismissed />
              ))}
            </div>
          )}
        </Section>

          </>
        )}

        {tab === "wave" && (
          <>
        <DrainRecords drains={data?.drains} loading={fleetLoading} failed={fleetFailed} />
        <Section
          title="Running drains"
          desc="Supervisor runs that are running now. Finished runs are on the Runs page."
        >
          {runningRuns.length === 0 ? (
            <div className="text-small text-muted">No drains running.</div>
          ) : (
            <ul className="space-y-1" data-testid="running-drains">
              {runningRuns.map((r) => (
                <li key={r.id} className="flex items-center gap-2 text-small">
                  <span className="font-medium text-fg">{r.name}</span>
                  <span className="font-mono text-faint">{r.scope}</span>
                  <Link
                    to={`${viewHref("runs")}?run=${encodeURIComponent(r.id)}`}
                    aria-label={`Run report for ${r.name}`}
                    className="ml-auto text-muted hover:text-fg-2"
                  >
                    Run report
                  </Link>
                </li>
              ))}
            </ul>
          )}
        </Section>
        {waves.length > 0 && (
          <div className="mb-4">
            <Button onClick={askEndWave}>End wave</Button>
          </div>
        )}
        <Section
          title="Provision a whole wave"
          desc="One seat per agent. A seat grants a role for one session and expires — paste it into the prompt, not the config. A WAVE is one round of work: its name becomes the branch prefix, and ending it revokes every seat and releases every lease it issued."
        >
          {/* Seats, not credentials. The credential goes into the client config ONCE and
              stays; a seat is what makes an agent a worker or a planner for this run. That
              split is what lets a client storing one MCP config for every agent — Cursor —
              run a fleet at all. */}
          <div className="mb-3 flex flex-wrap items-center gap-2">
            {WAVE_ROLES.map((r) => (
              <button
                key={r}
                onClick={() => setSeatPlan({ ...seatPlan, [r]: (seatPlan[r] ?? 0) + 1 })}
                className="rounded-[9px] border border-control px-3 py-1.5 text-[12px] text-muted transition-colors hover:text-fg-2"
              >
                + {r}
              </button>
            ))}
            <span className="font-mono text-small text-faint">
              {WAVE_ROLES.filter((r) => seatPlan[r]).map((r) => `${seatPlan[r]}x ${r}`).join(" · ") || "no seats yet"}
            </span>
            {Object.values(seatPlan).some(Boolean) && (
              <button onClick={() => setSeatPlan({})} className="text-small text-faint hover:text-fg-2">
                clear
              </button>
            )}
          </div>
          {/* The project is NAMED on the button, not only in the page chrome. `ProjectBar`
              already shows it — and an operator who has already misread which project is
              active will misread it there too. This is at the point of action. */}
          <Button onClick={issueSeats} disabled={!Object.values(seatPlan).some(Boolean) || minting}>
            {minting ? "Issuing…" : `Issue the seats into ${scope}`}
          </Button>
          {issued.length > 0 && (
            <div className="mt-3 space-y-2">
              {issued.map((s) => (
                <CopyRow key={s.id} label={`${s.role} for ${scope} — prompt + seat, shown once`}
                         value={primeSnippet(s.role, s.code, scope)} />
              ))}
              <p className="px-1 text-small text-faint">
                Paste each into that agent&apos;s prompt as{" "}
                <span className="font-mono">register_agent(enrolment_code=&quot;…&quot;)</span>. Two
                workers need two seats: agents sharing a seat share a session and cannot review
                each other.
              </p>
              <SupervisorHandoff seats={issued} wave={wave ?? "wave-1"} />
            </div>
          )}
          {((data?.seats ?? []).length > 0 || (data?.seats_collapsed?.count ?? 0) > 0) && (
            <div className="mt-3 space-y-1.5">
              {(data?.seats_collapsed?.count ?? 0) > 0 && (
                <div className="text-small text-faint">
                  {data!.seats_collapsed!.count} consumed or revoked seat{data!.seats_collapsed!.count === 1 ? "" : "s"} not listed
                </div>
              )}
              {/* Clearing leftovers is not ending the wave. Unused seats only — a consumed one
                  records which agent took what, and a live session is stopped by End wave. */}
              {data!.seats.some((s) => s.state === "unused" || s.state === "expired") && (
                <div className="flex justify-end">
                  {/* Sweeps unredeemed seats — unused AND expired, since an expired one is
                      already unusable and leaving it listed as "expired" forever is the
                      clutter this button exists to clear. Consumed seats are never touched. */}
                  <button onClick={clearUnusedSeats}
                          className="text-small text-muted hover:text-[color:var(--color-st-blocked)]">
                    Clear the {data!.seats.filter((s) => s.state === "unused" || s.state === "expired").length} unredeemed
                  </button>
                </div>
              )}
              {/* SPENT seats are collapsed, not listed. A revoked or expired seat is history —
                  after ending a wave the list was 19 dead rows deep and the two seats that
                  still mattered were invisible in it. Kept reachable rather than dropped,
                  because the chain of who took what is the audit trail. */}
              {liveSeats.map((s) => (
                <div key={s.id} className="flex items-center gap-3 rounded-[9px] border border-line-2 bg-surface-2 px-3 py-1.5">
                  <span className={cn("rounded-md border px-2 py-0.5 font-mono text-[10px] uppercase",
                                      ROLE_TONE[s.role] ?? "text-muted border-line-2")}>
                    {s.role}
                  </span>
                  <span className="font-mono text-small text-faint">{s.wave}</span>
                  <span className="min-w-0 flex-1 truncate text-small text-muted">
                    {s.state === "consumed" ? `taken by ${s.consumed_by}` : s.state}
                    {s.reissued_from && " · reissued"}
                  </span>
                  {/* A spent seat is not deleted — it is the record that something died, and
                      Reissue is the recovery path a single-use code needs. */}
                  {s.state !== "unused" && (
                    <button onClick={() => reissue(s.id)} className="text-small text-muted hover:text-fg">
                      Reissue
                    </button>
                  )}
                </div>
              ))}
              {spentSeats.length > 0 && (
                <button onClick={() => setShowSpentSeats((v) => !v)}
                        className="w-full pt-1 text-left text-small text-faint hover:text-fg-2">
                  {showSpentSeats ? "Hide" : "Show"} {spentSeats.length} spent
                </button>
              )}
              {showSpentSeats && spentSeats.map((s) => (
                <div key={s.id} className="flex items-center gap-3 rounded-[9px] border border-line-2 bg-surface-2 px-3 py-1.5 opacity-50">
                  <span className="rounded-md border border-line-2 px-2 py-0.5 font-mono text-[10px] uppercase text-muted">
                    {s.role}
                  </span>
                  <span className="font-mono text-small text-faint">{s.wave}</span>
                  <span className="min-w-0 flex-1 truncate text-small text-muted">
                    {s.state === "consumed" ? `taken by ${s.consumed_by}` : s.state}
                  </span>
                </div>
              ))}
            </div>
          )}
        </Section>

        <Preferences
          projectId={activeId}
          scope={scope}
          profile={data?.profile ?? null}
          policy={data?.policy ?? null}
          onSaved={() => { void refetch(); }}
        />

          </>
        )}

        {tab === "connections" && (
          <>
            {/* Credential provisioning sits WITH the roster: between them they answer
                one question — who can reach this project, and who is here now. It used
                to live beside a per-wave action, which put a once-per-machine job next
                to one you do every run. */}
        <details className="mb-7 rounded-[11px] border border-line-2 px-4 py-3" data-testid="connections-advanced">
          <summary className="cursor-pointer text-body font-medium text-fg-2">Advanced</summary>
          <div className="mt-4">
        <Section
          title="API keys that reach this project"
          desc={
            <>
              Which key each agent authenticates with. A wave-tagged key is a wave artifact — End
              wave sweeps those and never a hand-minted one. Mint a long-lived key in{" "}
              <Link to={settingsPath("project/api-keys")} className="text-fg-2 underline-offset-2 hover:underline">
                Settings → API keys
              </Link>
              .
            </>
          }
        >
            {(data?.credentials ?? []).length === 0 ? (
              <Empty>No API key reaches this project yet. Mint one in Settings — a seat is not a key.</Empty>
            ) : (
              <div className="space-y-1.5">
                {/* Revoked credentials collapse the same way seats do. After ending wave-1 the
                    list was 15 dead keys deep and the one credential still in use — the
                    operator's own — was lost in it. */}
                {expiredCreds.length > 0 && (
                  <div className="flex justify-end">
                    <button onClick={clearExpiredCredentials}
                            className="text-small text-muted hover:text-[color:var(--color-st-blocked)]">
                      Revoke the {expiredCreds.length} expired
                    </button>
                  </div>
                )}
                {liveCreds.length > 0 && deadCreds.length > 0 && (
                  <div className="flex justify-end">
                    <button onClick={() => setShowDeadCreds((v) => !v)}
                            className="text-small text-faint hover:text-fg-2">
                      {showDeadCreds ? "Hide" : "Show"} {deadCreds.length} revoked
                    </button>
                  </div>
                )}
                {(showDeadCreds ? data!.credentials : liveCreds).map((c) => (
                  <div key={c.id}
                       className={cn("flex items-center gap-3 rounded-[9px] border border-line-2 bg-surface-2 px-3 py-2",
                                     c.revoked && "opacity-50")}>
                    <span className="font-mono text-small text-muted-2">{c.prefix}</span>
                    <span className="min-w-0 flex-1 truncate text-[12px] text-fg-2">{c.name}</span>
                    {c.posture === "single" && (
                      <span className="font-mono text-[10px] text-faint">single</span>
                    )}
                    {c.wave
                      ? <span className="font-mono text-[10px] text-[color:var(--color-st-review)]">{c.wave} · swept by End wave</span>
                      : <span className="font-mono text-[10px] text-faint">yours · never swept</span>}
                    <span className="font-mono text-[10px] text-faint">
                      {c.agents} agent{c.agents === 1 ? "" : "s"}
                    </span>
                    {c.revoked
                      ? <span className="font-mono text-[10px] text-faint">revoked</span>
                      : <button onClick={() => revokeCredential(c.id)}
                                className="text-small text-muted hover:text-[color:var(--color-st-blocked)]">
                          Revoke
                        </button>}
                  </div>
                ))}
              </div>
            )}
        </Section>

        <Section
          title="Legacy: wave key"
          desc={
            <>
              Only if this client cannot share one MCP config. End wave revokes it.
              all-in-one is an ordinary{" "}
              <Link to={settingsPath("project/api-keys")} className="text-fg-2 underline-offset-2 hover:underline">
                API key in Settings
              </Link>
              {" "}— register without a seat. A wave is the specialised roles.
            </>
          }
        >
          {/* NOT deleted with the rest of PRD-19 E8, deliberately. G6 says nothing that works
              today stops working, and a role-narrowed key still does — the API is unchanged
              and this repo's own tests use one. all-in-one is NOT offered here: that posture
              is an un-enrolled agent on an ordinary API key (wave.ts already said so), and
              minting it as a wave key made End wave sweep the default install. */}
          <button
            onClick={() => setShowWaveKey((v) => !v)}
            aria-expanded={showWaveKey}
            className="text-[11.5px] text-muted transition-colors hover:text-fg-2"
          >
            {showWaveKey ? "▾" : "▸"} Legacy: mint a wave key
          </button>
          {showWaveKey && (
          <>
          <div className="mb-3 mt-3 flex flex-wrap gap-2">
            {WAVE_ROLES.map((r) => (
              // Selection is signalled by BACKGROUND and border, never by the role tone.
              // The roster badges keep the colours; a picker's job is "which one is selected".
              <button key={r} onClick={() => setRole(r)} aria-pressed={role === r}
                className={cn("rounded-[9px] border px-3 py-1.5 text-[12px] transition-colors",
                              role === r
                                ? "border-accent/50 bg-surface-3 text-fg"
                                : "border-control text-muted hover:text-fg-2")}>
                {r}
              </button>
            ))}
          </div>
          <Button onClick={mint}>
            Mint a {role} wave key
          </Button>
          {minted && (
            <div className="mt-3 space-y-2">
              {/* Shown once — keys are stored hashed and cannot be recovered. */}
              <CopyRow label="1. Key (shown once)" value={minted.plaintext} />
              {/* The REAL generator, shared with Settings → API Keys (AL-78): per-client
                  formats verified against each tool's docs, correct config filenames, and the
                  note that Grok needs an mcp-remote stdio bridge. This view first shipped a
                  two-branch stub of its own that handed the `claude mcp add` command to
                  Codex, Grok and opencode alike — found on the first real walk. */}
              {/* Fleet keys are minted pinned to the active project (mintFleetKey passes
                  project_id), so "project" is the key's real scope — not a guess. */}
              <McpInstall apiKey={minted.plaintext} keyScope="project" />
              <CopyRow label="3. Prime" value={primeSnippet(minted.role, undefined, scope)} />
            </div>
          )}
          </>
          )}
        </Section>
          </div>
          </details>
          </>
        )}

        {tab === "work" && (
          <>
        <Section title="Review queue" desc="Who built each item — the reason it needs somebody else.">
          {(data?.review_queue ?? []).length === 0 ? (
            <Empty>Nothing waiting for a second pair of eyes.</Empty>
          ) : (
            <div className="space-y-2">
              {data!.review_queue.map((r) => (
                <div key={r.id} className="flex items-center gap-3 rounded-[11px] border border-line-2 bg-surface-2 px-3 py-2.5">
                  <span className="font-mono text-small text-faint">{r.key}</span>
                  <span className="min-w-0 flex-1 truncate text-[13px] text-fg-2">{r.title}</span>
                  {/* GRPH-2942: the kit Hand-off — builder's face, arrow, reviewer's face, or
                      "no one yet" while nobody holds the review.
                      Every row, including one with no recorded builder: that builder is drawn
                      undeclared rather than the Hand-off being dropped. */}
                  <HandOff
                    builder={handOffParty(r.built_by, r.built_by_label, agents)}
                    reviewer={r.reviewed_by ? handOffParty(r.reviewed_by, null, agents) : null}
                  />
                  {/* The ban rendered as a NEGATIVE on the item, not as a list of who is
                      eligible. The refusal belongs to the item, and saying it this way makes
                      the invariant legible at a glance. */}
                  {r.built_by_label && (
                    <span className="text-small text-[color:var(--color-st-blocked)]">
                      {r.built_by_label} built it
                    </span>
                  )}
                  {/* WHO IS ON IT, and for how long (GRPH-771). A hold used to render
                      exactly like progress, so a review that had stalled and one under way
                      were the same row — the deployed diagnosis needed a database query to
                      tell them apart. A holder reporting anything but `reviewing` while
                      holding a claim is the contradiction worth showing, not hiding.
                      A LAPSED hold renders too, and says so (GRPH-991): a claim now expires
                      when its holder stops heartbeating, which makes `reviewed_by` null for
                      both "free, nobody has opened it" and "free, its reviewer died". Those
                      are not the same claim, and rendering nothing for the second is the
                      absence reading as clean in the one place an operator looks. */}
                  {(r.reviewed_by || r.lapsed_holder) && (
                    <span data-testid="review-hold"
                          className={cn("font-mono text-small",
                                        r.holder_state === "reviewing"
                                          ? "text-faint"
                                          : "text-[color:var(--color-st-blocked)]")}>
                      {r.reviewed_by
                        ? `${r.reviewed_by} · ${Math.floor((r.held_for_seconds ?? 0) / 60)}m`
                        : `${r.lapsed_holder} · hold lapsed`}
                      {/* Guarded on truthiness, not just on `!== "reviewing"`: a lapse on the
                          clock has no agent state to report, and the unguarded version
                          rendered the string "null" beside it. */}
                      {r.holder_state && r.holder_state !== "reviewing" && ` · ${r.holder_state}`}
                    </span>
                  )}
                  {/* TAKEN N TIMES, NO VERDICT. A hold that lapses and is immediately
                      re-taken by the same loop renders as a fresh review every time it is
                      read; the count is the only thing that tells them apart, so it appears
                      as soon as an item has been picked up more than once. */}
                  {r.review_takes > 1 && (
                    <span data-testid="review-takes"
                          className="font-mono text-small text-[color:var(--color-st-blocked)]">
                      taken {r.review_takes}×, no verdict
                    </span>
                  )}
                  {/* GRPH-1055. A clause no child can check used to sit here looking like
                      ordinary review, and five reviewers took it and left. The mark says a
                      person has to take it, and names the capability, so an empty hold is
                      not read as "nobody has looked". */}
                  {r.needs_human && (
                    <span data-testid="needs-human"
                          className="font-mono text-small text-[color:var(--color-st-blocked)]">
                      needs a human
                      {(r.clause_needs ?? []).filter((n) => n !== "human-only").length > 0
                        && ` · ${(r.clause_needs ?? []).filter((n) => n !== "human-only").join(", ")}`}
                    </span>
                  )}
                  {!r.needs_human && (r.clause_needs ?? []).length > 0 && (
                    <span data-testid="clause-needs"
                          className="font-mono text-small text-faint">
                      needs {r.clause_needs!.join(", ")}
                    </span>
                  )}
                </div>
              ))}
            </div>
          )}
        </Section>

        <ReviewSiblings siblings={data?.review_siblings} />

        <Section title="Clusters" desc="Non-colliding work, and why anything held back is waiting.">
          {(data?.clusters ?? []).length === 0 ? (
            <Empty>No ready work to partition.</Empty>
          ) : (
            <div className="space-y-2">
              {data!.clusters.map((c, i) => (
                <div key={i} className="rounded-[11px] border border-line-2 bg-surface-2 px-3 py-2.5">
                  <div className="flex items-center gap-2">
                    <span className="font-mono text-small text-faint">{c.items.join(" · ") || "—"}</span>
                    {c.predicted && (
                      <span className="rounded-md border border-line-2 px-1.5 py-0.5 text-[10px] text-muted">
                        predicted areas
                      </span>
                    )}
                  </div>
                  <div className="mt-0.5 font-mono text-[10.5px] text-faint">{c.areas.join(", ")}</div>
                  {/* Without the reason a queued cluster looks like the fleet being stuck, and
                      a human overrides the divvy. With it, they trust it. */}
                  {c.held_by && (
                    <div className="mt-1 text-small text-[color:var(--color-st-blocked)]">
                      collides on {c.blocked_on} — queued until {c.held_by} releases
                    </div>
                  )}
                </div>
              ))}
            </div>
          )}
        </Section>

        <ReservationWaits drains={data?.drains} />
          </>
        )}
       </div>
      </div>
    </div>
  );
}

function servesLabel(serves: FleetDrainHost["serves"]): string {
  if (serves === "all") return "serves all";
  if (Array.isArray(serves) && serves.length > 0) return `serves ${serves.join(", ")}`;
  return "scopes not reported";
}

/** The active GitHub rate-limit holds this host reported (GRPH-2633). An expired hold is
 *  history, not a wait; a reset that could not be read still holds. */
function hostRateWaits(drain: FleetDrain, host: FleetDrainHost) {
  const budget = drain.github_rate_limits;
  if (!budget || budget.measured !== true) return [];
  const name = host.host || host.agent_id;
  return (budget.identities ?? []).filter((row) => row.active && row.hosts.includes(name));
}

function rateLimitLabel(limit: string): string {
  return limit === "rest" ? "REST" : "GraphQL";
}

/** One drain record and the hosts serving it (GRPH-2600). Notices stay on the record. */
function DrainRecords({ drains, loading, failed }: {
  drains: FleetDrain[] | undefined;
  loading: boolean;
  failed: boolean;
}) {
  return (
    <Section
      title="Drain records"
      desc="One record per repo. Hosts join and leave; the record stays. A host that stopped declaring stays listed as not live."
    >
      {loading ? (
        <div className="text-small text-muted">Loading drain records…</div>
      ) : failed ? (
        <div className="text-small text-muted">Drain records could not be read.</div>
      ) : drains === undefined ? (
        <div className="text-small text-muted" data-testid="drain-records-unreported">
          Drain records were not reported by this server.
        </div>
      ) : drains.length === 0 ? (
        <div className="text-small text-muted" data-testid="drain-records-empty">No drain records.</div>
      ) : (
        <ul className="space-y-3" data-testid="drain-records">
          {drains.map((drain) => (
            <li key={drain.id} data-testid={`drain-record-${drain.name}`}
                className="rounded-[11px] border border-line-2 bg-surface-2 px-3 py-2.5">
              <div className="font-medium text-fg">{drain.name}</div>
              {drain.capable_merger === false && (
                <div className="mt-1 text-small text-[color:var(--color-st-blocked)]"
                     data-testid="drain-no-merger">
                  No live host of {drain.name} declares gh.
                </div>
              )}
              {/* GRPH-2633. An absent budget is "no host has reported", not "no limit was
                  hit"; a measured one with nothing active says the wait is over. */}
              {(!drain.github_rate_limits || drain.github_rate_limits.measured !== true) ? (
                <div className="mt-1 text-small text-muted" data-testid="drain-rate-unreported">
                  GitHub rate limits have not been reported for this record.
                </div>
              ) : (drain.github_rate_limits.identities ?? []).every((row) => !row.active) ? (
                <div className="mt-1 text-small text-muted" data-testid="drain-rate-clear">
                  Measured. No GitHub rate limit holds this record.
                </div>
              ) : null}
              {(drain.hosts ?? []).length === 0 ? (
                <div className="mt-1 text-small text-muted">No host has declared on this record.</div>
              ) : (
                <ul className="mt-2 space-y-2">
                  {(drain.hosts ?? []).map((host) => {
                    const missing = host.live && Array.isArray(host.missing) && host.missing.length > 0
                      ? host.missing : null;
                    return (
                      <li key={`${host.agent_id}-${host.host_id ?? host.host}`}
                          data-testid={`drain-host-${host.host || host.agent_id}`}
                          className="text-small">
                        <div className="flex flex-wrap items-baseline gap-x-2">
                          <span className="font-mono text-fg">{host.host || host.agent_id}</span>
                          <span className="text-faint">{servesLabel(host.serves)}</span>
                          {!host.live && <span className="text-muted">not declaring</span>}
                          {host.holds_merger && <span className="text-muted">holds the merger lease</span>}
                        </div>
                        <div className="font-mono text-[10.5px] text-faint">
                          {host.capabilities_known === false
                            ? "capabilities not declared"
                            : `capabilities ${(host.capabilities ?? []).join(", ") || "none"}`}
                          {" · "}
                          {host.seats} seat{host.seats === 1 ? "" : "s"}
                          {(host.leases ?? []).length > 0 && ` · leases ${(host.leases ?? []).join(", ")}`}
                          {host.seen_at && ` · declared ${host.seen_at}`}
                        </div>
                        {missing && (
                          <div className="text-small text-[color:var(--color-st-blocked)]"
                               data-testid="drain-host-missing">
                            {host.host || host.agent_id} is missing {missing.join(", ")}
                          </div>
                        )}
                        {hostRateWaits(drain, host).map((row) => (
                          <div key={row.identity}
                               className="text-small text-[color:var(--color-st-blocked)]"
                               data-testid="drain-host-rate-limit">
                            waiting on GitHub's {rateLimitLabel(row.limit)} limit for {row.identity}
                            {" "}until {row.reset_at ?? "the reset could not be read"}
                          </div>
                        ))}
                      </li>
                    );
                  })}
                </ul>
              )}
              {(drain.unjoined ?? []).map((row) => (
                <div key={`${row.agent_id}-${row.scope}`}
                     data-testid="drain-unjoined"
                     className="mt-2 text-small text-[color:var(--color-st-blocked)]">
                  {row.host || row.agent_id} (gbfleet {row.version || "unknown"}) is draining {row.scope} and has not joined this record.
                </div>
              ))}
            </li>
          ))}
        </ul>
      )}
    </Section>
  );
}

/** What builds beside a review, and which reviews wait on a conflicted rebase (GRPH-2844). */
function ReviewSiblings({ siblings }: { siblings?: FleetReviewSiblings }) {
  // An older server sends nothing: that is "not reported", never "nothing overlaps".
  const unreported = <Empty>This server does not report it.</Empty>;
  const row = "rounded-[11px] border border-line-2 bg-surface-2 px-3 py-2.5";
  return (
    <>
      <Section title="Building on files in review"
               desc="Each is rebased when the item in review merges.">
        {!siblings ? unreported : (
          <div className="space-y-2" data-testid="building-on-review">
            {siblings.building.length === 0 && (
              <Empty>No item being built shares a declared file with an item in review.</Empty>
            )}
            {siblings.building.map((b) => (
              <div key={`${b.id}-${b.review_id}`} className={row}>
                <div className="flex items-center gap-3">
                  <span className="font-mono text-small text-faint">{b.key}</span>
                  <span className="min-w-0 flex-1 truncate text-[13px] text-fg-2">{b.title}</span>
                  <span className="text-small text-[color:var(--color-st-review)]">
                    shares files with {b.review_key}
                  </span>
                </div>
                <div className="mt-0.5 font-mono text-[10.5px] text-faint">{b.files.join(", ")}</div>
              </div>
            ))}
            {siblings.undeclared.length > 0 && (
              <p className="text-small text-muted">
                Not known for {siblings.undeclared.join(", ")}: no files declared.
              </p>
            )}
          </div>
        )}
      </Section>

      <Section title="Waiting for a recheck"
               desc="A rebase conflicted and was resolved; these hunks changed.">
        {!siblings ? unreported : siblings.rechecks.length === 0 ? (
          <Empty>No item in review is waiting on a conflicted rebase.</Empty>
        ) : (
          <div className="space-y-2" data-testid="waiting-for-recheck">
            {siblings.rechecks.map((r) => (
              <div key={r.id} className={row}>
                <div className="flex items-center gap-3">
                  <span className="font-mono text-small text-faint">{r.key}</span>
                  <span className="min-w-0 flex-1 truncate text-[13px] text-fg-2">{r.title}</span>
                  <span className="text-small text-[color:var(--color-st-review)]">
                    {r.recheck_only
                      ? `${r.hunks.length} hunk${r.hunks.length === 1 ? "" : "s"} to recheck`
                      : "full review: not signed off before the rebase"}
                  </span>
                </div>
                <div className="mt-0.5 font-mono text-[10.5px] text-faint">
                  {r.hunks.join(", ") || "no hunk differs from a clean replay"}
                </div>
              </div>
            ))}
          </div>
        )}
      </Section>
    </>
  );
}

function Section({ title, desc, children }: { title: string; desc: React.ReactNode; children: React.ReactNode }) {
  return (
    <section className="mb-7">
      <h2 className="text-lead font-semibold tracking-tight">{title}</h2>
      <p className="mb-3 mt-0.5 text-[12px] text-muted">{desc}</p>
      {children}
    </section>
  );
}

function Empty({ children }: { children: React.ReactNode }) {
  return (
    <div className="rounded-[11px] border border-dashed border-line-2 px-3 py-6 text-center text-body text-muted">
      <Users size={16} className="mx-auto mb-2 opacity-50" />
      {children}
    </div>
  );
}

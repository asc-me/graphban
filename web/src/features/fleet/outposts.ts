import type { FleetAgent, FleetDrain } from "@/lib/types";

export interface OutpostAgent {
  id: string;
  key: string;
  label: string;
  state: string;
  vendor: string;
  model: string;
  tier: string;
  os: string;
  worktree: string;
  branch: string;
  /** How this agent connected: "gbfleet" when enrolled in a wave, "gban" otherwise. */
  via: string;
}

/** One drain a host serves, as the host last declared it (GRPH-2411). */
export interface OutpostDrain {
  drain: string;
  /** Seats the host holds for this drain now. */
  seats: number;
  capacity: number | null;
  adapters: string[];
  live: boolean;
}

export interface Outpost {
  host: string;
  specified: boolean;
  online: number;
  os: string;
  agents: OutpostAgent[];
  /** The drains this host serves, from each drain record's `hosts` (GRPH-2411). */
  drains: OutpostDrain[];
}

/** host -> the drains it serves. A host that stopped declaring stays, marked not live. */
export function drainsByHost(drains: FleetDrain[] | undefined): Map<string, OutpostDrain[]> {
  const out = new Map<string, OutpostDrain[]>();
  for (const drain of drains ?? []) {
    for (const h of drain.hosts ?? []) {
      const host = (h.host || "").trim();
      if (!host) continue;
      const rows = out.get(host) ?? [];
      rows.push({
        drain: drain.name,
        seats: h.seats ?? 0,
        capacity: h.capacity ?? null,
        adapters: h.adapters ?? [],
        live: !!h.live,
      });
      out.set(host, rows);
    }
  }
  for (const rows of out.values()) rows.sort((a, b) => a.drain.localeCompare(b.drain));
  return out;
}

/** "2 seats now", or what a stopped host last held. */
export function drainSeats(row: OutpostDrain): string {
  const seats = `${row.seats} seat${row.seats === 1 ? "" : "s"}`;
  return row.live ? `${seats} now` : `not declaring; last held ${seats}`;
}

/** Host-level OS: the values agents declared, never localhost-by-default. */
export function hostOs(agents: OutpostAgent[], specified: boolean): string {
  if (!specified) return "no host declared";
  const values = [...new Set(agents.map((a) => a.os).filter(Boolean))];
  if (values.length === 0) return "os not declared";
  if (values.length === 1) return values[0];
  return "mixed OS";
}

export type OutpostHint = { text: string; fixLabel: string; fixTo: "setup" | "fleet" | "" };

/** Hints the drawing can derive from the roster. Version-stale is omitted — we
 *  do not have a server version to compare against (PRD-47 G3). */
export function hostHint(post: Outpost): OutpostHint | null {
  if (!post.specified) {
    return {
      text: "Registered without a host capability or a model @ host label, so it can't be placed.",
      fixLabel: "",
      fixTo: "",
    };
  }
  const offlineHolding = post.agents.filter(
    (a) => a.state === "offline" && (a.branch || a.worktree),
  );
  if (offlineHolding.length > 0) {
    const one = offlineHolding[0];
    const where = one.branch || one.worktree;
    return {
      text: `Offline while holding ${where}. gbfleet reaps only when its wave ends.`,
      fixLabel: "Open on Fleet →",
      fixTo: "fleet",
    };
  }
  const offline = post.agents.filter((a) => a.state === "offline");
  if (offline.length > 0) {
    return {
      text: `${offline.length} agent${offline.length === 1 ? "" : "s"} offline. Check the machine is reachable and the agent process is running.`,
      fixLabel: "",
      fixTo: "",
    };
  }
  return null;
}

function capString(caps: Record<string, unknown> | undefined, key: string): string {
  const value = caps?.[key];
  return typeof value === "string" ? value.trim() : "";
}

/** The folder an agent registered from: the last part of its worktree path. */
function worktreeName(worktree: string | null | undefined): string {
  const match = /([^/\\]+)[/\\]*$/.exec(worktree || "");
  return match ? match[1] : "";
}

/** Host this agent registered from. Empty is unspecified — never localhost-by-default.
 *  GRPH-3348: a worktree or line name after `@` (`qwen4-max @ line-86 GRPH-3344`) is not a
 *  machine; it reads as unspecified. So does the folder the agent registered from, whatever
 *  it is called (`wave-1`, `watch-review-ready-GRPH-3336-1`, `line-89-bounce`). The
 *  documented `opus @ mac:wt-2` keeps `mac`: the colon says it was written as a host.
 *  Kept in step with `outpost_host` in backend/app/services/projects.py. */
export function outpostHost(agent: FleetAgent): string {
  const fromCaps = capString(agent.capabilities, "host");
  if (fromCaps) return fromCaps;
  const match = /@\s*([^:\s]+)(:?)/.exec(agent.label || "");
  const token = match ? match[1] : "";
  // gbfleet also names reviewer worktrees review-<item key>-<slot>, e.g. review-GRPH-3336-1.
  if (/^(?:line|wt|review-[A-Za-z][A-Za-z0-9]{1,3}-\d+)-\d+$/.test(token)) return "";
  if (token && match && !match[2] && token === worktreeName(agent.worktree)) return "";
  return token;
}

export function outpostAgent(agent: FleetAgent): OutpostAgent {
  const caps = agent.capabilities || {};
  return {
    id: agent.id,
    key: agent.key,
    label: agent.label,
    state: agent.state,
    vendor: capString(caps, "vendor"),
    model: capString(caps, "model"),
    tier: capString(caps, "tier"),
    os: capString(caps, "os") || capString(caps, "platform"),
    worktree: agent.worktree || "",
    branch: agent.branch || "",
    via: agent.enrolled ? "gbfleet" : "gban",
  };
}

/**
 * Group roster rows into gban/gbfleet hosts (GRPH-866).
 *
 * Live agents first inside a host; unspecified hosts sort last. An empty list means
 * nobody has registered — that is not "zero outposts found and that is fine".
 */
export function groupOutposts(agents: FleetAgent[], drains?: FleetDrain[]): Outpost[] {
  const buckets = new Map<string, Outpost>();
  const served = drainsByHost(drains);
  for (const agent of agents) {
    if (agent.dismissed) continue;
    const host = outpostHost(agent);
    const key = host || "unspecified";
    let bucket = buckets.get(key);
    if (!bucket) {
      bucket = { host: key, specified: host !== "", online: 0, os: "", agents: [], drains: [] };
      buckets.set(key, bucket);
    }
    const row = outpostAgent(agent);
    bucket.agents.push(row);
    if (row.state !== "offline") bucket.online += 1;
  }
  // A host serving a drain is an outpost even when none of its agents is on the roster now.
  for (const [host, rows] of served) {
    let bucket = buckets.get(host);
    if (!bucket) {
      bucket = { host, specified: true, online: 0, os: "", agents: [], drains: [] };
      buckets.set(host, bucket);
    }
    bucket.drains = rows;
  }
  const list = [...buckets.values()];
  for (const bucket of list) {
    bucket.agents.sort((a, b) => Number(a.state === "offline") - Number(b.state === "offline"));
    bucket.os = hostOs(bucket.agents, bucket.specified);
  }
  list.sort((a, b) => {
    if (a.specified !== b.specified) return a.specified ? -1 : 1;
    return a.host.localeCompare(b.host);
  });
  return list;
}

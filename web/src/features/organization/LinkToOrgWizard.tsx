import { useQueryClient } from "@tanstack/react-query";
import * as React from "react";

import { backfillProgress, cloudTagText, sentText, SyncProgressBar, waitingText } from "@/components/shell/CloudTag";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { noteGitopsUnlinked } from "@/features/settings/GitopsPanel";
import { api } from "@/lib/api";
import { copyText, selectText } from "@/lib/clipboard";
import { errorDetail } from "@/lib/errors";
import { useProjects } from "@/lib/queries";
import { CONSOLE_URL } from "@/lib/routes";
import type {
  CloudProject,
  LinkStartResult,
  LocalSyncProject,
  ProjectPushResult,
  SyncProjectState,
  SyncStatus,
} from "@/lib/types";
import { cn } from "@/lib/cn";

/**
 * The Link to an org wizard (GRPH-P67 §5): ① Console · ② Sign in · ③ Projects · ④ First push.
 * It replaces the paste-a-key form. No screen here asks for, shows or mints a key.
 */
export type WizardStep = 1 | 2 | 3 | 4;

const RAIL = ["Console", "Sign in", "Projects", "First push"] as const;
const LOCAL = "";
const CREATE = "create";
const SEAT_REMOVED = ["seat_removed", "token_revoked", "key_refused"];

type SyncLevel = "sync" | "digests" | "local";
type SyncChoice = { level: SyncLevel; target: string };

/** Sync to org: the stored mapping's target, else the cloud project whose tag matches, else
 *  create-in-org. The tag is the project's tag, never its name: a name that happens to read
 *  like a tag is not a match. */
function syncChoice(p: SyncProjectState, cloud: CloudProject[], tag: string): SyncChoice {
  if (p.mapped && p.cloud_project_id) return { level: "sync", target: p.cloud_project_id };
  const want = tag.trim().toUpperCase();
  const hit = want ? cloud.find((c) => (c.tag || "").trim().toUpperCase() === want) : undefined;
  return { level: "sync", target: hit?.id || CREATE };
}

/** A stored mapping keeps its stored level (`stored`, from `GET /api/sync/projects` `local`):
 *  digests stays digests and local stays local. Only an unmapped project, or a mapping whose
 *  level was not reported, gets the first-link default of sync. */
function defaultChoice(p: SyncProjectState, cloud: CloudProject[], tag: string, stored?: SyncLevel): SyncChoice {
  if (p.mapped && p.cloud_project_id) {
    if (stored === "local") return { level: "local", target: LOCAL };
    if (stored === "digests") return { level: "digests", target: p.cloud_project_id };
  }
  return syncChoice(p, cloud, tag);
}

function storedChoice(projects: SyncProjectState[]): Record<string, SyncChoice> {
  const out: Record<string, SyncChoice> = {};
  for (const p of projects) {
    out[p.project_id] = p.mapped && p.cloud_project_id
      ? { level: "sync", target: p.cloud_project_id }
      : { level: "local", target: LOCAL };
  }
  return out;
}

/** How often ③'s live list reads `GET /api/sync/projects` while a row is saving or sending. */
export const LIVE_POLL_MS = 2500;

/** One row of ③'s live list (GRPH-2660). `pending` has not been sent yet; `saving` is in flight. */
type LiveRow = { phase: "pending" | "saving" | "saved" | "failed"; reason?: string };

function reducedMotion(): boolean {
  // No matchMedia (jsdom, old browsers) is treated as reduced: the row is removed at once.
  return typeof window === "undefined" || typeof window.matchMedia !== "function"
    || window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

/** The reason a row's save failed, named for a person. Never the bare "Failed to fetch". */
export function saveFailure(e: unknown, tag: string): string {
  const owner = takenOwner(e);
  if (owner !== null) return `Tag ${tag} is owned by another box (${owner})`;
  const raw = e instanceof Error ? e.message : "";
  if (e instanceof TypeError || /failed to fetch|networkerror|load failed/i.test(raw)) {
    return "This box didn't answer";
  }
  const detail = errorDetail(e, "");
  if (/could not reach the console|timed out|timeout/i.test(detail)) return "Console didn't answer";
  return detail || "Couldn't save";
}

/** The row's live status line once its save is stored. `null` status is "not read yet". */
function liveStatus(
  level: SyncLevel,
  status: LocalSyncProject | undefined | "unknown" | null,
): { text: string; tone: "muted" | "ok" | "warn" | "fail"; bar?: number; parked?: boolean } {
  if (level === "digests") return { text: "Digests on", tone: "ok" };
  if (status === null) return { text: "Queued", tone: "muted" };
  // A failed read, or a project the read did not report, is unknown — never 0%.
  if (status === "unknown" || status === undefined) return { text: "Status unknown", tone: "muted" };
  const b = status.backfill;
  if (!b || b.state === "off") return { text: "Status unknown", tone: "muted" };
  if (!("total" in b)) return { text: "Queued", tone: "muted" };
  if (b.state === "done") return { text: "Synced", tone: "ok" };
  if (b.state === "refused") return { text: "The console refused this project's sync", tone: "fail" };
  const sent = `Sending ${b.confirmed.toLocaleString("en-US")} of ${b.total.toLocaleString("en-US")}`;
  if (b.state === "parked") {
    const why = status.parked?.reasons?.[0];
    return {
      text: `${sent} · ${b.parked.toLocaleString("en-US")} waiting${why ? ` · ${why}` : ""}`,
      tone: "warn", bar: b.total ? b.confirmed / b.total : undefined, parked: true,
    };
  }
  if (b.confirmed === 0) return { text: "Queued", tone: "muted" };
  return { text: sent, tone: "muted", bar: b.total ? b.confirmed / b.total : undefined };
}

/** `409 tag_taken` carries the owner. Anything else is a normal save error. */
export function takenOwner(e: unknown): string | null {
  if (typeof e !== "object" || e === null || (e as { status?: number }).status !== 409) return null;
  const message = e instanceof Error ? e.message : "";
  try {
    const body = JSON.parse(message) as { detail?: string; owner_label?: string };
    if (body.detail === "tag_taken") return body.owner_label || "another deployment";
  } catch {
    return null;
  }
  return null;
}

/** The ☁ tag for a cloud project: its console tag, else the stored one, else `?` — never the
 * id and never the name (GRPH-1562). */
export function tagOf(p: CloudProject | undefined, stored?: string | null): string {
  return cloudTagText(p?.tag || stored);
}

/** Where "③ finished with nothing chosen" is remembered. Saving an empty project map leaves
 *  no row on the server, so the box cannot tell "never chose" from "chose nothing"; this
 *  browser remembers it until Unlink clears it (GRPH-1563). */
export const LINK_FINISHED_KEY = "graphban.link.finished";

export function linkFinished(): boolean {
  try {
    return window.localStorage.getItem(LINK_FINISHED_KEY) === "1";
  } catch {
    return false;
  }
}

export function setLinkFinished(on: boolean) {
  try {
    if (on) window.localStorage.setItem(LINK_FINISHED_KEY, "1");
    else window.localStorage.removeItem(LINK_FINISHED_KEY);
  } catch {
    /* storage unavailable: resume falls back to ③ */
  }
}

/** The first unfinished step (design L3 "Resume"), or `null` for the Linked window.
 *  - a sign-in in flight → ② waiting, even on a linked box signing in again (GRPH-1575)
 *  - no token → ② (① only when no console URL is known and no sign-in is pending)
 *  - signed in, nothing mapped, wizard never finished → ③
 *  - mapped but never pushed → ④
 *  - otherwise → Linked.
 *  A key link (`legacy`, or a key baked in by env) is linked and still syncing: it opens the
 *  Linked window, whose relink line offers Sign in again. */
export function resumeTarget(status: SyncStatus, finished = linkFinished()): WizardStep | null {
  if (status.sign_in_pending) return 2;
  if (!status.signed_in) {
    // A link that still holds a credential (a migrated key, or one baked in by env) is
    // linked and syncing — that is the Linked window, not a missing token.
    if (status.linked && (status.legacy || status.credential_set)) return null;
    return status.cloud_url || status.sign_in_pending ? 2 : 1;
  }
  const mapped = status.projects.filter((p) => p.mapped);
  if (mapped.length === 0) return finished ? null : 3;
  if (mapped.every((p) => !p.last_push_result)) return 4;
  return null;
}

/**
 * The one link controller (GRPH-1564). Settings → Sync / Link and the Organization window both
 * run it off `GET /api/sync/status`, so the two can never disagree on whether the box is linked,
 * which step is unfinished, or what pushed. `wizard` is true while the wizard should show.
 */
export function useLinkFlow(status: SyncStatus | undefined, fallbackReadOnly = false) {
  const qc = useQueryClient();
  const [step, setStep] = React.useState<WizardStep | null>(null);
  // Done closes the wizard for this visit even before the refetched status lands.
  const [closed, setClosed] = React.useState(false);
  const [busy, setBusy] = React.useState(false);
  const resume = status ? resumeTarget(status) : null;
  // A sign-in in flight holds the wizard open at ②: once it is approved the status no longer
  // says pending, and the wizard must stay to move on to ③ rather than vanish (GRPH-1575).
  const pending = !!status?.sign_in_pending;
  React.useEffect(() => {
    if (pending) setStep((s) => s ?? 2);
  }, [pending]);
  const wizard = !!status && (step !== null || (resume !== null && !(closed && status.signed_in)));
  // Only a box admin may link, re-point or unlink; can_link answers it on a linked AND an
  // unlinked box (GRPH-1537). An older API without it falls back to the caller's answer.
  const readOnly = status?.can_link === false || (status?.can_link === undefined && fallbackReadOnly);

  const refresh = () => {
    qc.invalidateQueries({ queryKey: ["sync-status"] });
    qc.invalidateQueries({ queryKey: ["sync-org"] });
    qc.invalidateQueries({ queryKey: ["platform"] });
  };
  // Prefix of keys.gitops(id). Link is instance-wide; do not first-paint a pre-link (or
  // pre-unlink) GitopsView.
  const dropGitops = () => qc.removeQueries({ queryKey: ["gitops"] });

  async function unlink() {
    setBusy(true);
    try {
      await api.syncUnlink();
      setLinkFinished(false);
      setClosed(false);
      setStep(null);
      noteGitopsUnlinked();
      dropGitops();
      refresh();
    } finally {
      setBusy(false);
    }
  }

  return {
    wizard,
    initialStep: step ?? resume ?? undefined,
    readOnly,
    busy,
    openAt: (s: WizardStep) => setStep(s),
    onLinked: () => {
      dropGitops();
      refresh();
    },
    onDone: () => {
      setStep(null);
      setClosed(true);
      refresh();
    },
    unlink,
  };
}

/** The step the wizard opens at when nobody named one. */
export function resumeStep(status: SyncStatus): WizardStep {
  return resumeTarget(status) ?? 4;
}

function refusalText(reason: string | undefined, org: string): string {
  switch (reason) {
    case "declined":
      return "The code was declined in the console.";
    case "expired":
      return "This code expired. Get a new code.";
    case "not_member":
      return "That account isn't a member of an org.";
    case "no_seat":
      return `You don't have a seat in ${org || "this org"}. Ask an org admin.`;
    case "seat_removed":
    case "token_revoked":
      return `Your seat in ${org || "this org"} was removed. Nothing is syncing.`;
    case "key_refused":
      return "This link used a key. Sign in to keep syncing.";
    default:
      return reason || "The sign-in was refused.";
  }
}

type Line = { text: string; tone: "wait" | "ok" | "red" | "grey" | "muted" };

/** A rail node's state (`Org Link.dc.html`): ✓ done · ◌ pending · ✕ refused · ? unknown. */
type NodeState = "done" | "pending" | "fail" | "unknown";
const GLYPH: Record<NodeState, { g: string; aria: string; cls: string }> = {
  done: { g: "✓", aria: "done", cls: "text-st-done" },
  pending: { g: "◌", aria: "pending", cls: "text-muted" },
  fail: { g: "✕", aria: "refused", cls: "text-st-blocked" },
  unknown: { g: "?", aria: "unknown", cls: "text-muted" },
};

/** `https://cloud.graphban.dev/link` → `cloud.graphban.dev/link`. */
function bare(url: string): string {
  return url.replace(/^https?:\/\//, "").replace(/\/$/, "");
}

function hostOf(url: string): string {
  try {
    return new URL(url).host;
  } catch {
    return bare(url) || "the console";
  }
}

/** "Expires in N minutes." from the console's `expires_at`; null when it sent none. */
export function expiryText(expiresAt: string | undefined, now = Date.now()): string | null {
  if (!expiresAt) return null;
  const t = new Date(expiresAt).getTime();
  if (Number.isNaN(t)) return null;
  const min = Math.max(0, Math.ceil((t - now) / 60000));
  if (min === 0) return "This code has expired.";
  return `Expires in ${min} ${min === 1 ? "minute" : "minutes"}.`;
}

/** "Couldn't reach <host>: <reason>." — the backend's reason, never a guess. */
export function unreachableText(url: string, reason: string | undefined | null): string {
  const r = (reason ?? "").trim().replace(/\.$/, "");
  return r ? `Couldn't reach ${hostOf(url)}: ${r}.` : `Couldn't reach ${hostOf(url)}.`;
}

const YOUR_STEP = (
  <span className="block font-mono text-[10px] uppercase tracking-wide text-accent">YOUR STEP</span>
);

export function LinkToOrgWizard({
  status,
  initialStep,
  readOnly = false,
  onLinked,
  onDone,
  pollMs = LIVE_POLL_MS,
}: {
  status: SyncStatus;
  initialStep?: WizardStep;
  readOnly?: boolean;
  onLinked?: () => void;
  onDone?: () => void;
  /** ③'s live-list read interval. Tests shorten it. */
  pollMs?: number;
}) {
  const [step, setStep] = React.useState<WizardStep>(initialStep ?? resumeStep(status));
  // The env URL comes from console_url_env, set even on an unlinked box (GRPH-1537).
  const envUrl = status.console_url_env ?? "";
  const [url, setUrl] = React.useState(envUrl || status.cloud_url || CONSOLE_URL);
  // A sign-in already in flight is resumed, never replaced: its code may already be approved
  // in the console, and a new code would strand it (GRPH-1575).
  const resumed = React.useRef(!!status.pending_sign_in && (initialStep ?? resumeStep(status)) === 2);
  const [start, setStart] = React.useState<LinkStartResult | null>(() => {
    const p = status.pending_sign_in;
    if (!resumed.current || !p) return null;
    return {
      status: "started",
      console_url: p.console_url,
      user_code: p.user_code,
      verification_url: p.verification_url,
      expires_at: p.expires_at ?? undefined,
      interval: p.interval ?? undefined,
    };
  });
  const [signIn, setSignIn] = React.useState<
    "waiting" | "approved" | "refused" | "unreachable"
  >("waiting");
  const [refusal, setRefusal] = React.useState<string | undefined>();
  const [unreachable, setUnreachable] = React.useState<string | undefined>();
  const [org, setOrg] = React.useState(status.org);
  const [email, setEmail] = React.useState(status.linked_email ?? "");
  const [copied, setCopied] = React.useState("");
  // The label whose copy failed: its text is selected for a manual ⌘C / Ctrl+C (GRPH-2744).
  const [manual, setManual] = React.useState("");
  const [err, setErr] = React.useState<string | null>(null);
  const [starting, setStarting] = React.useState(false);

  async function begin() {
    setErr(null);
    setStart(null);
    setSignIn("waiting");
    setUnreachable(undefined);
    setCopied("");
    setManual("");
    setStep(2);
    resumed.current = false;
    setStarting(true);
    try {
      const r = await api.syncLinkStart(envUrl || url.trim());
      if (r.status === "started") setStart(r);
      else if (r.status === "refused") {
        setSignIn("refused");
        setRefusal(r.reason);
      } else {
        setUnreachable(r.reason);
        setSignIn("unreachable");
      }
    } catch (e) {
      setUnreachable(errorDetail(e, "the request failed"));
      setSignIn("unreachable");
    } finally {
      setStarting(false);
    }
  }

  // Poll while a code is on screen and nothing has answered yet.
  React.useEffect(() => {
    if (step !== 2 || !start || signIn !== "waiting") return;
    let live = true;
    const ms = Math.max(10, (start.interval ?? 3) * 1000);
    const ask = async () => {
      try {
        const r = await api.syncLinkPoll();
        if (!live) return;
        if (r.status === "approved") {
          setOrg(r.org ?? "");
          setEmail(r.email ?? "");
          setSignIn("approved");
          onLinked?.();
          // A resumed code was approved while no tab watched it: carry on to ③.
          if (resumed.current) setStep(3);
        } else if (r.status === "refused") {
          setSignIn("refused");
          setRefusal(r.reason);
        } else if (r.status === "unknown") {
          setUnreachable(r.reason);
          setSignIn("unreachable");
        }
      } catch (e) {
        if (live) {
          setUnreachable(errorDetail(e, "the request failed"));
          setSignIn("unreachable");
        }
      }
    };
    // A resumed code may have been approved while no tab was open: ask at once.
    if (resumed.current) void ask();
    const t = window.setInterval(ask, ms);
    return () => {
      live = false;
      window.clearInterval(t);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [step, start, signIn]);

  // "Copied" is the button's own visible label for a moment, not a screen-reader-only note.
  const copyTimer = React.useRef<number | undefined>(undefined);
  React.useEffect(() => () => window.clearTimeout(copyTimer.current), []);
  async function copy(label: string, text: string) {
    const ok = await copyText(text);
    window.clearTimeout(copyTimer.current);
    if (!ok) {
      // Plain http on a LAN host: no clipboard API and the legacy copy failed too. Select
      // the visible text for a manual copy — "Copied" would be a lie (GRPH-2744).
      setCopied("");
      setManual(label);
      const el = document.querySelector(`[data-copy-text="${label}"]`);
      if (el) selectText(el);
      return;
    }
    setManual("");
    setCopied(label);
    copyTimer.current = window.setTimeout(() => setCopied(""), 1500);
  }
  const copyLabel = (label: string, idle: string) => (copied === label ? "Copied" : idle);
  const manualHint = (label: string) =>
    manual === label ? (
      <span className="text-small text-faint" data-testid="manual-copy">
        Press ⌘C / Ctrl+C to copy.
      </span>
    ) : null;

  // ③ Projects
  const [cloud, setCloud] = React.useState<{
    state: "loading" | "ok" | "refused" | "unknown";
    projects: CloudProject[];
    reason?: string;
    /** The stored sync level per local project, from the same read. */
    levels: Record<string, SyncLevel>;
  }>({ state: "loading", projects: [], levels: {} });
  // Opening at ④ uses the stored mapping: unmapped is local only. Step ③ applies the
  // first-link default (sync, create-in-org unless the tag already matches) once the
  // cloud list and the local tags have both been read.
  const [rows, setRows] = React.useState<Record<string, SyncChoice>>(() => storedChoice(status.projects));
  const [applied, setApplied] = React.useState(false);
  // ③ after Next (GRPH-2660): the live sync list. `null` is the editable list.
  const [live, setLive] = React.useState<Record<string, LiveRow> | null>(null);
  // The per-project status the box reports, read while the live list is open.
  // `null` is not read yet; "unknown" is a failed read, shown as unknown and never as 0%.
  const [liveRead, setLiveRead] = React.useState<Record<string, LocalSyncProject> | "unknown" | null>(null);
  const [leaving, setLeaving] = React.useState<string[]>([]);
  const [showLocal, setShowLocal] = React.useState(false);
  const [saveCount, setSaveCount] = React.useState({ at: 0, of: 0 });
  // Rows saved since the last status read started: a read from before the save is stale.
  const awaiting = React.useRef<Set<string>>(new Set());
  const touched = React.useRef<Record<string, boolean>>({});
  const [pushes, setPushes] = React.useState<ProjectPushResult[] | null>(null);
  const [pushing, setPushing] = React.useState(false);
  const [saving, setSaving] = React.useState(false);
  // Push later reveals the command; it never closes the wizard (design L3).
  const [later, setLater] = React.useState(false);
  const projectsQ = useProjects();

  const loadCloud = React.useCallback(async () => {
    setCloud({ state: "loading", projects: [], levels: {} });
    setApplied(false);
    try {
      const r = await api.syncCloudProjects();
      const levels: Record<string, SyncLevel> = {};
      for (const l of r.local ?? []) levels[l.project_id] = l.sync_level;
      setCloud({ state: r.status, projects: r.projects ?? [], reason: r.reason, levels });
    } catch {
      setCloud({ state: "unknown", projects: [], levels: {} });
    }
  }, []);
  React.useEffect(() => {
    if (step === 3) void loadCloud();
  }, [step, loadCloud]);
  React.useEffect(() => {
    if (step !== 3 || cloud.state !== "ok" || !projectsQ.isFetched) return;
    setRows((prev) => {
      const next = { ...prev };
      for (const p of status.projects) {
        if (touched.current[p.project_id]) continue;
        const tag = projectsQ.data?.find((x) => x.id === p.project_id)?.tag ?? "";
        next[p.project_id] = defaultChoice(p, cloud.projects, tag, cloud.levels[p.project_id]);
      }
      return next;
    });
    setApplied(true);
  }, [step, cloud, projectsQ.isFetched, projectsQ.data, status.projects]);

  // ③ live list: read the per-project status every few seconds while a row is saving or
  // sending. A failed read is "unknown" for every row — it is never shown as 0%.
  const liveSyncIds = live
    ? status.projects.filter((p) => rows[p.project_id]?.level === "sync").map((p) => p.project_id)
    : [];
  const stillMoving = !!live && (
    Object.values(live).some((r) => r.phase === "pending" || r.phase === "saving")
    || liveSyncIds.some((id) => {
      if (live[id]?.phase !== "saved") return false;
      if (liveRead === null || liveRead === "unknown" || awaiting.current.has(id)) return true;
      const b = liveRead[id]?.backfill;
      // `off` on a row just saved as sync is the box not caught up yet: keep reading.
      return !b || b.state === "running" || b.state === "off";
    })
  );
  React.useEffect(() => {
    if (step !== 3 || !live || !stillMoving) return;
    let gone = false;
    const read = async () => {
      const asked = new Set(awaiting.current);
      try {
        const r = await api.syncCloudProjects();
        if (gone) return;
        if (!r.local) {
          for (const id of asked) awaiting.current.delete(id);
          setLiveRead("unknown");
          return;
        }
        const byId: Record<string, LocalSyncProject> = {};
        for (const l of r.local) byId[l.project_id] = l;
        // Only a read that began after a row's save speaks for that row.
        for (const id of asked) awaiting.current.delete(id);
        setLiveRead(byId);
      } catch {
        if (gone) return;
        // A failed read is unknown for every row, the ones just saved included.
        for (const id of asked) awaiting.current.delete(id);
        setLiveRead("unknown");
      }
    };
    const timer = window.setInterval(() => void read(), pollMs);
    return () => {
      gone = true;
      window.clearInterval(timer);
    };
  }, [step, live, stillMoving, pollMs]);

  const rowOf = (id: string): SyncChoice => rows[id] ?? { level: "local", target: LOCAL };
  const syncedCount = status.projects.filter((p) => rowOf(p.project_id).level === "sync").length;
  const digestsCount = status.projects.filter((p) => rowOf(p.project_id).level === "digests").length;
  /** The tag for cloud project `id`; `local` is the row whose stored tag is the fallback. */
  const nameOf = (id: string, local?: SyncProjectState) => {
    if (id === CREATE) return "NEW";
    return tagOf(
      cloud.projects.find((p) => p.id === id),
      local && local.cloud_project_id === id ? local.cloud_project_tag : null,
    );
  };

  function writeRow(id: string, row: SyncChoice) {
    touched.current[id] = true;
    setRows((prev) => ({ ...prev, [id]: row }));
  }

  function onSelect(id: string, value: string) {
    if (!value) writeRow(id, { level: "local", target: LOCAL });
    else if (value === CREATE) writeRow(id, { level: "sync", target: CREATE });
    else {
      const level = rowOf(id).level === "digests" ? "digests" : "sync";
      writeRow(id, { level, target: value });
    }
  }

  function selectAll() {
    const next: Record<string, SyncChoice> = {};
    for (const p of status.projects) {
      const tag = projectsQ.data?.find((x) => x.id === p.project_id)?.tag ?? "";
      // Select all chooses every project; a stored digests project stays digests.
      next[p.project_id] = cloud.levels[p.project_id] === "digests"
        ? defaultChoice(p, cloud.projects, tag, "digests")
        : syncChoice(p, cloud.projects, tag);
      touched.current[p.project_id] = true;
    }
    setRows(next);
  }

  /** The level and target this project already has on the box, or null when it is not known. */
  function unchanged(p: SyncProjectState, row: SyncChoice): boolean {
    const stored = cloud.levels[p.project_id];
    const mapped = !!(p.mapped && p.cloud_project_id);
    if (row.level === "local") return !mapped || stored === "local";
    if (!mapped || row.target === CREATE || !stored) return false;
    return stored === row.level && p.cloud_project_id === row.target;
  }

  function bodyOf(row: SyncChoice) {
    return row.target === CREATE
      ? { sync_level: "sync", create_in_org: true }
      : !row.target
        ? { sync_level: row.level }
        : {
          sync_level: row.level,
          cloud_project_id: row.target,
          cloud_project_tag: cloud.projects.find((c) => c.id === row.target)?.tag ?? "",
        };
  }

  const setLiveRow = (id: string, row: LiveRow) =>
    setLive((prev) => (prev ? { ...prev, [id]: row } : prev));

  /** Save one project. A failure is that row's, with its reason; the other rows go on. */
  async function saveOne(p: SyncProjectState): Promise<boolean> {
    const row = rowOf(p.project_id);
    setLiveRow(p.project_id, { phase: "saving" });
    try {
      const saved = await api.putProjectSync(
        p.project_id, row.level === "local" ? { sync_level: "local" } : bodyOf(row),
      );
      // A create the console never answered stores nothing: the save is not done.
      const started = saved?.backfill;
      if (started && started.reason && !started.seeding) {
        setLiveRow(p.project_id, { phase: "failed", reason: saveFailure(new Error(started.reason), tagFor(p)) });
        return false;
      }
      awaiting.current.add(p.project_id);
      setLiveRow(p.project_id, { phase: "saved" });
      return true;
    } catch (e) {
      setLiveRow(p.project_id, { phase: "failed", reason: saveFailure(e, tagFor(p)) });
      return false;
    }
  }

  /** ③ Next: turn the list into the live sync list and save only what changed. */
  async function saveAndPush() {
    setSaving(true);
    setErr(null);
    setLiveRead(null);
    setShowLocal(false);
    const entries = status.projects.map((p) => ({ p, row: rowOf(p.project_id) }));
    const changed = entries.filter(({ p, row }) => !unchanged(p, row));
    const first: Record<string, LiveRow> = {};
    for (const { p } of entries) {
      first[p.project_id] = { phase: changed.some((c) => c.p.project_id === p.project_id) ? "pending" : "saved" };
    }
    setLive(first);
    const locals = entries.filter(({ row }) => row.level === "local").map(({ p }) => p.project_id);
    if (!reducedMotion() && locals.length) {
      setLeaving(locals);
      window.setTimeout(() => setLeaving([]), 300);
    } else {
      setLeaving([]);
    }
    let failed = 0;
    try {
      // Local first, while the mapping row still exists, so leaving sync can purge. Each
      // project is saved on its own: nothing replaces the whole map, so a refused create
      // leaves every stored mapping, its own included, where it was.
      const order = [...changed.filter(({ row }) => row.level === "local"), ...changed.filter(({ row }) => row.level !== "local")];
      for (const [i, { p }] of order.entries()) {
        setSaveCount({ at: i + 1, of: order.length });
        if (!(await saveOne(p))) failed += 1;
      }
    } finally {
      setSaving(false);
    }
    // Choosing nothing at ③ is a finished link: reopening shows Linked, not ③.
    if (!failed && entries.every(({ row }) => row.level === "local")) {
      setLinkFinished(true);
      setLive(null);
      setStep(4);
    }
  }

  async function retryRow(p: SyncProjectState) {
    setSaving(true);
    setSaveCount({ at: 1, of: 1 });
    try {
      await saveOne(p);
    } finally {
      setSaving(false);
    }
  }

  async function retryParked(p: SyncProjectState) {
    try {
      await api.retryParked(p.project_id);
    } catch (e) {
      setLiveRow(p.project_id, { phase: "failed", reason: saveFailure(e, tagFor(p)) });
    }
  }

  /** ③ Continue: every row is saved. Sending carries on in the background. */
  function continueOn() {
    setLinkFinished(status.projects.every((p) => rowOf(p.project_id).level === "local"));
    setLive(null);
    setStep(4);
  }

  async function push() {
    setPushing(true);
    setErr(null);
    try {
      const r = await api.syncPushAll();
      setPushes(r.projects);
    } catch (e) {
      setErr(errorDetail(e, "Could not push."));
    } finally {
      setPushing(false);
    }
  }

  const seatRemoved = !!pushes?.length && pushes.every(
    (p) => p.status === "refused" && SEAT_REMOVED.includes(p.reason ?? ""),
  );
  const done = pushes?.filter((p) => p.status === "done").length ?? 0;
  // ④'s rows are the projects chosen at ③ (initialised from the stored mapping).
  const toPush = status.projects.filter((p) => rowOf(p.project_id).level !== "local");
  const nothingToPush = toPush.length === 0;
  const refused = pushes?.filter((p) => p.status === "refused").length ?? 0;

  // ④ live progress (GRPH-2659): read each chosen sync project's first sync every few seconds
  // until all of them are done. A failed read is "unknown" for every row — never 0%.
  const [pushRead, setPushRead] = React.useState<Record<string, LocalSyncProject> | "unknown" | null>(null);
  const pushSyncIds = step === 4
    ? toPush.filter((p) => rowOf(p.project_id).level === "sync").map((p) => p.project_id)
    : [];
  const pushSyncKey = pushSyncIds.join(",");
  const allSent = pushSyncIds.length > 0 && pushRead !== null && pushRead !== "unknown"
    && pushSyncIds.every((id) => backfillProgress(pushRead[id])?.state === "done");
  React.useEffect(() => {
    if (step !== 4 || !pushSyncKey || allSent) return;
    let gone = false;
    const read = async () => {
      try {
        const r = await api.syncCloudProjects();
        if (gone) return;
        if (!r.local) {
          setPushRead("unknown");
          return;
        }
        const byId: Record<string, LocalSyncProject> = {};
        for (const l of r.local) byId[l.project_id] = l;
        setPushRead(byId);
      } catch {
        if (!gone) setPushRead("unknown");
      }
    };
    void read();
    const timer = window.setInterval(() => void read(), pollMs);
    return () => {
      gone = true;
      window.clearInterval(timer);
    };
  }, [step, pushSyncKey, allSent, pollMs]);
  const consoleUrl = envUrl || url.trim() || status.cloud_url || CONSOLE_URL;
  const orgLabel = org || status.org || "the org";
  const local = status.projects.length - syncedCount - digestsCount;
  // Digests is reported as digests, never folded into synced or local.
  const counts = digestsCount
    ? `${syncedCount} synced · ${digestsCount} digests · ${local} local`
    : `${syncedCount} synced · ${local} local`;

  // Rows at ③ are labelled with the local project's tag, not its long name (which is the
  // label's tooltip). A failed projects read falls back to the name.
  const tagFor = (p: SyncProjectState) => projectsQ.data?.find((x) => x.id === p.project_id)?.tag || p.name;

  let line: Line;
  const cloudSeatRefused = step === 3 && cloud.state === "refused" && SEAT_REMOVED.includes(cloud.reason ?? "");
  if ((step <= 2 && signIn === "refused") || cloudSeatRefused) line = { text: "SIGN-IN · REFUSED", tone: "red" };
  else if (step <= 2 && signIn === "unreachable") line = { text: "CONSOLE · UNREACHABLE", tone: "grey" };
  else if (step === 1 || (step === 2 && signIn === "waiting" && !start && !starting))
    // No code exists yet: muted with a still dot (GRPH-1520's status-line list).
    line = { text: "SIGN-IN · NOT YET", tone: "muted" };
  else if (step === 2 && signIn === "waiting") line = { text: "SIGN-IN · WAITING", tone: "wait" };
  else if (step === 2) line = { text: `SIGNED IN · ${orgLabel.toUpperCase()}`, tone: "ok" };
  else if (step === 3 && cloud.state === "unknown") line = { text: "CONSOLE · UNREACHABLE", tone: "grey" };
  else if (step === 3)
    line = {
      text: `PROJECTS · ${counts.toUpperCase()}`,
      // Green only once something syncs (digests included); nothing chosen yet is muted.
      tone: syncedCount + digestsCount > 0 ? "ok" : "muted",
    };
  else if (nothingToPush) line = { text: "PUSH · NOTHING TO PUSH", tone: "muted" };
  else if (pushing) line = { text: "PUSH · PUSHING", tone: "wait" };
  else if (seatRemoved) line = { text: "SIGN-IN · SEAT REMOVED", tone: "red" };
  else if (!pushes) line = { text: "PUSH · NOT YET", tone: "muted" };
  else if (refused) line = { text: `PUSH · ${done} DONE · ${refused} REFUSED`, tone: "red" };
  else if (done === 0) line = { text: "CONSOLE · UNREACHABLE", tone: "grey" };
  // Green only once something is done.
  else line = { text: `PUSH · ${done} DONE · 0 REFUSED`, tone: "ok" };
  const pulsing = line.tone === "wait";

  // The rail (Org Link.dc.html): a glyph and a sub-line per node.
  const signedInNow = signIn === "approved";
  const signInDone = signedInNow || step > 2;
  const who = [org || status.org, email].filter(Boolean).join(" · ");
  const totalNodes = (pushes ?? []).reduce((n, p) => n + (p.status === "done" ? p.nodes ?? 0 : 0), 0);
  const nodes: [NodeState, string][] = [
    [step > 1 ? "done" : "pending", bare(consoleUrl)],
    step < 2
      ? ["pending", "your step"]
      : signInDone
        ? ["done", who || "signed in"]
        : signIn === "refused"
          ? ["fail", "refused"]
          : signIn === "unreachable"
            ? ["unknown", "couldn't reach"]
            : ["pending", start ? "waiting…" : "your step"],
    step < 3
      ? ["pending", "not yet"]
      : step > 3
        ? ["done", counts]
        : cloud.state === "unknown"
          ? ["unknown", "couldn't reach"]
          : cloud.state === "refused"
            ? ["fail", "refused"]
            : ["pending", counts],
    step < 4
      ? ["pending", "not yet"]
      : nothingToPush
        ? ["done", "nothing to push"]
        : pushing
          ? ["pending", "pushing…"]
          : seatRemoved
            ? ["fail", "seat removed"]
            : refused
              ? ["fail", `refused · ${refused}`]
              : pushes && done === 0
                ? ["unknown", "couldn't reach"]
                : done
                  ? ["done", `${totalNodes.toLocaleString("en-US")} nodes`]
                  : ["pending", "not yet"],
  ];

  // ← Back / Next → (bottom right). A disabled Next always says why.
  let nextLabel = "Next →";
  let nextOff = false;
  let nextWhy = "";
  let onNext: () => void = () => {};
  if (step === 1) {
    nextOff = readOnly || !(envUrl || url.trim()) || starting;
    nextWhy = !(envUrl || url.trim()) ? "Enter the console's URL." : "";
    onNext = begin;
  } else if (step === 2) {
    nextOff = !signedInNow;
    nextWhy = nextOff
      ? signIn === "waiting" && start
        ? "Approve the code in the console first."
        : signIn === "waiting"
          ? "Get a sign-in code first."
          : "Sign in first."
      : "";
    onNext = () => setStep(3);
  } else if (step === 3 && live) {
    const failedRows = Object.values(live).filter((r) => r.phase === "failed").length;
    if (saving) {
      nextOff = true;
      nextWhy = `Saving ${saveCount.at} of ${saveCount.of}…`;
    } else if (failedRows) {
      nextLabel = "Continue";
      nextOff = true;
      nextWhy = failedRows === 1
        ? "1 project didn't save. Retry it, or go back to change it."
        : `${failedRows} projects didn't save. Retry them, or go back to change them.`;
    } else {
      nextLabel = "Continue";
      nextOff = readOnly;
      onNext = continueOn;
    }
  } else if (step === 3) {
    // Next waits for the rows to carry the stored levels: until `applied`, every mapped
    // row is still the storedChoice placeholder (sync), and saving would rewrite a
    // stored digests project as sync.
    nextOff = readOnly || saving || cloud.state !== "ok" || !applied;
    nextWhy = cloud.state === "loading" || (cloud.state === "ok" && !applied)
        ? "Reading projects…"
        : cloud.state !== "ok"
          ? "Projects couldn't be loaded."
          : "";
    onNext = () => void saveAndPush();
  } else if (nothingToPush || done > 0) {
    nextLabel = "Done";
    onNext = () => onDone?.();
  } else if (seatRemoved) {
    nextLabel = "Sign in again";
    nextOff = readOnly;
    onNext = begin;
  } else {
    nextLabel = pushing ? "Pushing…" : pushes ? "Push again" : "Push now";
    nextOff = readOnly || pushing;
    onNext = () => void push();
  }

  const cmdLink = `graphban link --cloud-url ${consoleUrl}`;

  return (
    <div className="rounded-[13px] border border-line-2 bg-surface-2 p-4" data-testid="link-wizard">
      <ol className="mb-3 grid grid-cols-2 gap-2 sm:grid-cols-4" aria-label="Link steps">
        {RAIL.map((label, i) => {
          const [state, sub] = nodes[i];
          const gl = GLYPH[state];
          const cur = step === i + 1;
          return (
            <li
              key={label}
              data-rail-node={i + 1}
              data-state={state}
              aria-current={cur ? "step" : undefined}
              className={cn(
                "flex min-w-0 flex-col gap-0.5 rounded-[8px] border px-2.5 py-1.5",
                cur ? "border-accent/70 bg-accent/5" : state === "fail" ? "border-st-blocked/45" : "border-line-2",
              )}
            >
              <span className="flex items-center gap-1.5 font-mono text-small">
                <span className={cur ? "text-accent" : "text-faint"}>{["①", "②", "③", "④"][i]}</span>
                <span className={cur ? "text-accent" : "text-fg"}>{label}</span>
                <span aria-label={gl.aria} className={cn("ml-auto", gl.cls)}>
                  {gl.g}
                </span>
              </span>
              <span data-rail-sub className={cn("truncate font-mono text-[10px]", state === "unknown" ? "text-muted" : "text-faint")}>
                {sub}
              </span>
            </li>
          );
        })}
      </ol>
      <div
        role="status"
        data-tone={line.tone}
        className={cn(
          "mb-4 flex items-center gap-2 font-mono text-[10px] uppercase tracking-wide",
          line.tone === "red" && "text-st-blocked",
          line.tone === "ok" && "text-st-done",
          (line.tone === "grey" || line.tone === "muted") && "text-faint",
          // Waiting is muted (the dot pulses); never lime or amber — Org Link.dc.html.
          line.tone === "wait" && "text-muted",
        )}
      >
        <span
          data-testid="status-dot"
          data-pulse={pulsing ? "true" : "false"}
          className={cn("h-1.5 w-1.5 rounded-full bg-current", pulsing && "animate-pulse motion-reduce:animate-none")}
        />
        {line.text}
      </div>

      {readOnly && (
        <p id="link-readonly" className="mb-3 text-small text-faint">
          Only a box admin can link this deployment. You can see where it stands here.
        </p>
      )}

      {step === 1 && (
        <div className="space-y-1.5">
          <label className="block text-small text-muted" htmlFor="console-url">
            Console URL
          </label>
          <Input
            id="console-url"
            value={envUrl || url}
            readOnly={!!envUrl || readOnly}
            aria-describedby="console-url-help"
            onChange={(e) => setUrl(e.target.value)}
          />
          {envUrl ? (
            <p id="console-url-help" className="flex flex-wrap items-baseline gap-2 text-small text-faint">
              <span className="font-mono text-[10px] uppercase tracking-wide text-muted">SOURCE · env</span>{" "}
              <span>
                Set by this deployment's environment. Change{" "}
                <code className="font-mono text-[10.5px]">SYNC_CLOUD_URL</code> to move it.
              </span>
            </p>
          ) : (
            <p id="console-url-help" className="text-small text-faint">
              The address of your org's Graphban console.
            </p>
          )}
        </div>
      )}

      {step === 2 && (
        <div className="space-y-3">
          {!start && signIn === "waiting" && !signedInNow && (
            <Button size="sm" onClick={begin} disabled={readOnly || starting}>
              {starting ? "Getting a code…" : "Get a sign-in code"}
            </Button>
          )}
          {start && signIn === "waiting" && (
            <div className="space-y-2" data-testid="code-block">
              {YOUR_STEP}
              <div className="flex items-center gap-3">
                <span className="font-mono text-[22px] tracking-[0.2em]" data-testid="user-code" data-copy-text="code">
                  {start.user_code}
                </span>
                <Button size="sm" variant="ghost" onClick={() => void copy("code", start.user_code ?? "")}>
                  {copyLabel("code", "Copy")}
                </Button>
                {manualHint("code")}
              </div>
              <p className="text-small text-muted">
                Open <strong className="font-mono font-semibold text-fg" data-copy-text="link">{bare(start.verification_url ?? "")}</strong> and
                enter the code.
              </p>
              <div className="flex flex-wrap items-center gap-2">
                <a
                  className="inline-flex h-8 items-center rounded-[8px] border border-control px-3 text-[12px]"
                  href={start.verification_url}
                  target="_blank"
                  rel="noreferrer"
                >
                  Open the console →
                </a>
                <Button size="sm" variant="ghost" onClick={() => void copy("link", start.verification_url ?? "")}>
                  {copyLabel("link", "Copy link")}
                </Button>
                {manualHint("link")}
                {expiryText(start.expires_at) && (
                  <span className="text-small text-faint" data-testid="expiry">
                    {expiryText(start.expires_at)}
                  </span>
                )}
              </div>
              <p className="text-small text-muted">Waiting for you to approve it in the console.</p>
            </div>
          )}
          {signedInNow && (
            <p className="text-body text-st-done">
              ✓ Signed in to {orgLabel}
              {email ? " as " : ""}
              {email ? <code className="font-mono text-[12px]">{email}</code> : null}.
            </p>
          )}
          {signIn === "refused" && (
            <>
              <p className="flex gap-1.5 text-body text-st-blocked">
                <span aria-hidden>✕</span>
                <span className="text-st-blocked">{refusalText(refusal, orgLabel)}</span>
              </p>
              <Button size="sm" onClick={begin}>
                Get a new code
              </Button>
            </>
          )}
          {signIn === "unreachable" && (
            <>
              <p className="text-body text-faint" data-testid="unreachable">
                ? {unreachableText(consoleUrl, unreachable)}
              </p>
              <Button size="sm" onClick={begin}>
                Try again
              </Button>
            </>
          )}
          {!signedInNow && (
            <div className="space-y-1" data-testid="prefer-terminal">
              <span className="block font-mono text-[10px] uppercase tracking-wide text-faint">PREFER THE TERMINAL?</span>
              <div className="flex items-center gap-2">
                <code className="min-w-0 flex-1 truncate rounded-[6px] border border-line-2 bg-surface-3 px-2 py-1 font-mono text-small">
                  <span aria-hidden className="text-faint">$ </span>
                  <span data-copy-text="cmd">{cmdLink}</span>
                </code>
                <Button size="sm" variant="ghost" onClick={() => void copy("cmd", cmdLink)}>
                  {copyLabel("cmd", "Copy")}
                </Button>
                {manualHint("cmd")}
              </div>
            </div>
          )}
        </div>
      )}

      {step === 3 && (
        <div className="space-y-3">
          {YOUR_STEP}
          {cloud.state === "loading" && <p className="text-body text-faint">Reading projects…</p>}
          {cloud.state === "unknown" && (
            <>
              <p className="text-body text-faint" data-testid="unreachable">
                ? {unreachableText(consoleUrl, cloud.reason)}
              </p>
              <Button size="sm" onClick={() => void loadCloud()}>
                Try again
              </Button>
            </>
          )}
          {cloud.state === "refused" && (
            <>
              <p className="text-body text-st-blocked">{refusalText(cloud.reason, orgLabel)}</p>
              {SEAT_REMOVED.includes(cloud.reason ?? "") && (
                <Button size="sm" onClick={begin} disabled={readOnly}>
                  Sign in again
                </Button>
              )}
            </>
          )}
          {cloud.state === "ok" && !applied && <p className="text-body text-faint">Reading projects…</p>}
          {live && (
            <div className="space-y-2" data-testid="live-sync-list">
              <div role="list" aria-label="Syncing projects" className="space-y-2">
                {status.projects.map((p) => {
                  const row = rowOf(p.project_id);
                  const st = live[p.project_id] ?? { phase: "saved" };
                  // A Local only row leaves the list once it is saved; a failed one stays to say why.
                  if (row.level === "local" && st.phase !== "failed" && !leaving.includes(p.project_id)) return null;
                  const out = row.level === "local" && st.phase !== "failed";
                  let body: React.ReactNode;
                  if (st.phase === "failed") {
                    body = (
                      <span className="flex flex-wrap items-center gap-2">
                        <span className="text-small text-st-blocked" data-live-status="failed">{st.reason}</span>
                        <Button size="sm" variant="ghost" onClick={() => void retryRow(p)} disabled={readOnly || saving}>
                          Retry
                        </Button>
                      </span>
                    );
                  } else if (st.phase === "pending" || st.phase === "saving") {
                    const creating = st.phase === "saving" && row.target === CREATE;
                    body = (
                      <span className="text-small text-muted" data-live-status={st.phase}>
                        {creating ? `Creating in ${orgLabel}…` : "Saving…"}
                      </span>
                    );
                  } else if (out) {
                    body = <span className="text-small text-faint">Local only</span>;
                  } else {
                    const read = awaiting.current.has(p.project_id) || liveRead === null
                      ? null
                      : liveRead === "unknown" ? liveRead : liveRead[p.project_id];
                    const shown = liveStatus(row.level, read);
                    body = (
                      <span className="flex min-w-0 flex-1 flex-col gap-1">
                        <span className="flex flex-wrap items-center gap-2">
                          <span
                            data-live-status={shown.text}
                            className={cn(
                              "text-small",
                              shown.tone === "ok" && "text-st-done",
                              shown.tone === "warn" && "text-st-wait",
                              shown.tone === "fail" && "text-st-blocked",
                              shown.tone === "muted" && "text-muted",
                            )}
                          >
                            {shown.text}
                          </span>
                          {(shown.parked || shown.tone === "fail") && (
                            <Button
                              size="sm"
                              variant="ghost"
                              disabled={readOnly || saving}
                              onClick={() => void (shown.parked ? retryParked(p) : retryRow(p))}
                            >
                              Retry
                            </Button>
                          )}
                        </span>
                        {shown.bar !== undefined && (
                          <span
                            role="progressbar"
                            aria-label={`${tagFor(p)} sent`}
                            aria-valuemin={0}
                            aria-valuemax={100}
                            aria-valuenow={Math.round(shown.bar * 100)}
                            className="block h-0.5 w-full max-w-[220px] overflow-hidden rounded-full bg-line-2"
                          >
                            <span className="block h-full bg-accent" style={{ width: `${Math.round(shown.bar * 100)}%` }} />
                          </span>
                        )}
                      </span>
                    );
                  }
                  return (
                    <div
                      key={p.project_id}
                      role="listitem"
                      data-live-row={p.project_id}
                      data-leaving={out ? "true" : undefined}
                      className={cn(
                        "flex flex-wrap items-center gap-3 transition-all duration-300 motion-reduce:transition-none",
                        out && "max-h-0 overflow-hidden opacity-0",
                      )}
                    >
                      <span className="w-32 min-w-0 truncate font-mono text-body" title={p.name}>
                        {tagFor(p)}
                      </span>
                      {body}
                    </div>
                  );
                })}
              </div>
              {(() => {
                const locals = status.projects.filter(
                  (p) => rowOf(p.project_id).level === "local" && live[p.project_id]?.phase !== "failed",
                );
                if (!locals.length) return null;
                return (
                  <>
                    <p className="text-small text-faint" data-testid="stay-local">
                      {locals.length === 1 ? "1 project stays local" : `${locals.length} projects stay local`}
                      {" · "}
                      <button
                        type="button"
                        className="text-accent underline-offset-2 hover:underline"
                        aria-expanded={showLocal}
                        onClick={() => setShowLocal((v) => !v)}
                      >
                        {showLocal ? "Hide" : "Show"}
                      </button>
                    </p>
                    {showLocal && (
                      <div role="list" aria-label="Local projects (read-only)" className="space-y-1">
                        {locals.map((p) => (
                          <div key={p.project_id} role="listitem" className="flex items-center gap-3 text-small text-faint">
                            <span className="w-32 truncate font-mono" title={p.name}>{tagFor(p)}</span>
                            <span>Local only</span>
                          </div>
                        ))}
                      </div>
                    )}
                  </>
                );
              })()}
            </div>
          )}
          {cloud.state === "ok" && applied && !live && (
            <>
              <p className="text-body text-muted">
                {cloud.projects.length === 0
                  ? `No cloud project is reachable in ${orgLabel}. Sync to org creates one for each local tag.`
                  : `Sync to org, digests only, or local only. Create in org is the default when no cloud project matches the tag.`}
              </p>
              <Button size="sm" variant="ghost" onClick={selectAll} disabled={readOnly}>
                Select all
              </Button>
              <div role="list" aria-label="Local projects" className="space-y-3">
                {status.projects.map((p: SyncProjectState) => {
                  const row = rowOf(p.project_id);
                  const id = `link-proj-${p.project_id}`;
                  const selectValue = row.level === "local" ? LOCAL : row.target === CREATE ? CREATE : row.target;
                  return (
                    <div key={p.project_id} role="listitem" className="space-y-1">
                      <div className="flex flex-wrap items-center gap-3">
                        <label htmlFor={id} className="min-w-0 flex-1 truncate font-mono text-body" title={p.name}>
                          {tagFor(p)}
                        </label>
                        <fieldset className="flex flex-wrap gap-2" aria-label={`Sync level for ${p.name}`}>
                          {([
                            ["sync", "Sync to org"],
                            ["digests", "Digests only"],
                            ["local", "Local only"],
                          ] as const).map(([level, label]) => (
                            <label key={level} className="flex items-center gap-1 text-small">
                              <input
                                type="radio"
                                name={`level-${p.project_id}`}
                                checked={row.level === level}
                                disabled={readOnly || (level === "digests" && cloud.projects.length === 0)}
                                onChange={() => {
                                  if (level === "local") writeRow(p.project_id, { level: "local", target: LOCAL });
                                  else if (level === "digests") {
                                    const target = row.target && row.target !== CREATE ? row.target : (cloud.projects[0]?.id ?? LOCAL);
                                    writeRow(p.project_id, { level: "digests", target });
                                  } else {
                                    const tag = projectsQ.data?.find((x) => x.id === p.project_id)?.tag ?? "";
                                    writeRow(p.project_id, syncChoice(p, cloud.projects, tag));
                                  }
                                }}
                              />
                              {label}
                            </label>
                          ))}
                        </fieldset>
                        {cloud.projects.length > 0 && (
                          <select
                            id={id}
                            aria-label={`Cloud project for ${p.name}`}
                            value={selectValue}
                            disabled={readOnly}
                            onChange={(e) => onSelect(p.project_id, e.target.value)}
                            className="h-8 rounded-[8px] border border-control bg-surface-2 px-2 text-[12px]"
                          >
                            <option value={LOCAL}>Local only</option>
                            <option value={CREATE}>Create in org</option>
                            {cloud.projects.map((c) => (
                              <option key={c.id} value={c.id}>
                                {tagOf(c)}
                              </option>
                            ))}
                          </select>
                        )}
                        <span className="w-28 font-mono text-[10px] text-faint">
                          {row.level === "local"
                            ? "local only"
                            : row.target === CREATE
                              ? "create in org"
                              : `☁ ${nameOf(row.target, p)}`}
                        </span>
                      </div>
                    </div>
                  );
                })}
              </div>
              {syncedCount + digestsCount === 0 && (
                <p className="text-small text-faint">
                  Nothing will sync. The box stays linked to {orgLabel}.
                </p>
              )}
            </>
          )}
          {err && <p className="text-small text-st-blocked">{err}</p>}
        </div>
      )}

      {step === 4 && (
        <div className="space-y-3">
          {seatRemoved && (
            <p role="alert" className="text-body text-st-blocked">
              ✕ Your seat in {orgLabel} was removed. Nothing is syncing.
            </p>
          )}
          {nothingToPush && (
            <p className="text-body text-muted">Nothing to push. Every project is local only.</p>
          )}
          {toPush.map((p) => {
            const r = pushing ? undefined : pushes?.find((x) => x.project_id === p.project_id);
            const chosen = rowOf(p.project_id);
            const tag = nameOf(chosen.target || p.cloud_project_id || "", p);
            const isSync = chosen.level === "sync";
            const read = !isSync || pushRead === null ? undefined : pushRead === "unknown" ? "unknown" : pushRead[p.project_id];
            const fill = read && read !== "unknown" ? backfillProgress(read) : null;
            const waiting = !!fill && fill.parked > 0 && fill.state !== "done" && fill.state !== "refused";
            let progress: React.ReactNode = null;
            if (isSync && pushRead !== null) {
              if (!fill) {
                progress = <span className="text-small text-faint" data-push-progress="unknown">Sync status unknown</span>;
              } else if (fill.state === "done") {
                progress = <span className="text-small text-st-done" data-push-progress="done">First sync done · {sentText(fill)}</span>;
              } else if (fill.state === "refused") {
                progress = <span className="text-small text-st-blocked" data-push-progress="refused">The box could not read this project&apos;s sync</span>;
              } else {
                progress = (
                  <span className="flex flex-col gap-1" data-push-progress={waiting ? "parked" : "running"}>
                    <SyncProgressBar fraction={fill.fraction} parked={waiting} label={`${p.name} sent`} />
                    <span className={cn("text-small", waiting ? "text-st-review" : "text-fg-2")}>
                      {sentText(fill)}{waiting ? ` · ${waitingText(fill)}` : ""}
                    </span>
                  </span>
                );
              }
            }
            return (
              <div key={p.project_id} data-push-row className="space-y-1">
              <div className="flex items-baseline gap-3 text-body">
                <span className="w-32 truncate">{p.name}</span>
                {pushing && <span className="font-mono text-[10px] uppercase text-muted">◌ PUSHING…</span>}
                {!pushing && !r && <span className="text-faint">☁ {tag}</span>}
                {r?.status === "done" && (
                  <span className="text-st-done">
                    Pushed {(r.nodes ?? 0).toLocaleString("en-US")} nodes and{" "}
                    {(r.edges ?? 0).toLocaleString("en-US")} edges to {tag}
                    {r.at ? ` at ${new Date(r.at).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" })}` : ""}.
                  </span>
                )}
                {r?.status === "refused" && (
                  <span className="text-st-blocked">
                    {seatRemoved ? "☁ REFUSED" : `No access to ${tag}. Ask an org admin.`}
                  </span>
                )}
                {r?.status === "unknown" && (
                  <span className="text-faint">? UNKNOWN — {unreachableText(consoleUrl, r.reason)}</span>
                )}
              </div>
              {progress && <div className="pl-[8.75rem]">{progress}</div>}
              </div>
            );
          })}
          {allSent && (
            <p role="status" className="text-body text-st-done" data-testid="push-all-sent">
              {pushSyncIds.length === 1
                ? "The chosen project is synced."
                : `All ${pushSyncIds.length} chosen projects are synced.`}
            </p>
          )}
          {seatRemoved && (
            <p className="text-small text-faint">
              Anyone with a seat in {orgLabel} can sign this box in. Your project choices are kept
              and checked again.
            </p>
          )}
          {err && <p className="text-small text-st-blocked">{err}</p>}
          {!nothingToPush && done === 0 && !seatRemoved && !pushes && !pushing && (
            <button
              type="button"
              className="text-small text-accent underline-offset-2 hover:underline"
              aria-expanded={later}
              onClick={() => setLater(true)}
            >
              Push later
            </button>
          )}
          {later && !nothingToPush && done === 0 && !seatRemoved && (
            <div className="space-y-2" data-testid="push-later">
              <p className="text-small text-faint">
                ④ stays pending. Run this on the box when you're ready.
              </p>
              <div className="flex items-center gap-2">
                <code className="rounded-[6px] border border-line-2 bg-surface-3 px-2 py-1 font-mono text-small" data-copy-text="command">
                  graphban sync
                </code>
                <Button size="sm" variant="ghost" onClick={() => void copy("command", "graphban sync")}>
                  {copyLabel("command", "Copy")}
                </Button>
                {manualHint("command")}
              </div>
            </div>
          )}
        </div>
      )}

      <div className="mt-4 flex flex-wrap items-center justify-end gap-2 border-t border-line pt-3" data-testid="wizard-nav">
        {nextOff && nextWhy && !readOnly && (
          <span id="link-next-why" className="mr-auto text-small text-faint">
            {nextWhy}
          </span>
        )}
        {step === 4 && !nothingToPush && (
          <Button size="sm" variant="ghost" onClick={() => onDone?.()} disabled={saving}>
            Finish in background
          </Button>
        )}
        {step === 4 && done > 0 && (
          <Button size="sm" variant="ghost" onClick={() => void push()} disabled={readOnly || pushing}>
            {pushing ? "Pushing…" : "Push again"}
          </Button>
        )}
        {step > 1 && (
          <Button
            size="sm"
            variant="ghost"
            // From ③'s live list, Back returns to the editable list with the choices kept.
            onClick={() => (step === 3 && live ? setLive(null) : setStep((step - 1) as WizardStep))}
            disabled={pushing || saving}
          >
            ← Back
          </Button>
        )}
        <Button
          size="sm"
          onClick={onNext}
          disabled={nextOff}
          // Read-only: the admin note above is the reason; otherwise the line beside Next.
          aria-describedby={nextOff ? (readOnly ? "link-readonly" : nextWhy ? "link-next-why" : undefined) : undefined}
        >
          {nextLabel}
        </Button>
      </div>
    </div>
  );
}
